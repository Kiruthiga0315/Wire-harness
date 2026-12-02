"""Wire harness inspection pipeline (reference traced on FA Board No. 8).

    python pipeline.py input              (a folder or a single image)
    python pipeline.py input --color black
    python pipeline.py input --strict

Steps: quality check -> alignment -> enhancement -> find wire and terminals
       in this photo -> compare with the reference route -> images and report
"""
import argparse, csv, json, sys
from pathlib import Path
import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
EXT = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff"}


class Reject(Exception):
    """Image cannot be inspected reliably."""


def ellipse(n):
    return cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (n, n))


class Pipeline:
    def __init__(self):
        g = HERE / "golden"
        self.cfg = json.loads((HERE / "config.json").read_text())
        self.al = json.loads((g / "alignment.json").read_text())
        self.outline = json.loads((g / "outline.json").read_text())
        self.gold = self._read(g / "golden.png")
        self.harness = self._read(g / "harness_mask.png", cv2.IMREAD_GRAYSCALE)
        self.sift = cv2.SIFT_create(nfeatures=12000, contrastThreshold=0.02)
        # match on the board itself, never on the harness
        fixed = cv2.bitwise_not(cv2.dilate(self.harness, ellipse(21)))
        gray = cv2.cvtColor(self.gold, cv2.COLOR_BGR2GRAY)
        self.gkp, self.gdes = self.sift.detectAndCompute(gray, fixed)
        found, _ = self.find_terminals(*self.pixels(self.gold))
        self.unchecked = {t["id"] for t in found if not t["ok"]}

    @staticmethod
    def _read(path, flag=cv2.IMREAD_COLOR):
        im = cv2.imread(str(path), flag)
        if im is None:
            sys.exit(f"Cannot read {path}")
        return im

    # 1. quality
    def quality(self, img):
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        small = cv2.resize(gray, (1600, round(1600 * gray.shape[0] / gray.shape[1])))
        sharp = cv2.Laplacian(small, cv2.CV_64F).var()
        bright = small.mean()
        if sharp < self.cfg["min_sharpness"]:
            raise Reject(f"blurred (sharpness {sharp:.0f})")
        lo, hi = self.cfg["brightness_range"]
        if not lo <= bright <= hi:
            raise Reject(f"bad exposure (brightness {bright:.0f})")

    # lens model (division model), valid only for the calibrated camera size
    def _lens(self, shape):
        W, H = self.al["source_size"]
        if (shape[1], shape[0]) != (W, H):
            return None
        S = W / 2
        centre = np.array([W / 2, H / 2]) + np.array(self.al["center_offset"]) * S
        return self.al["k1"], self.al["k2"], centre, S

    @staticmethod
    def _undistort(pts, lens):
        k1, k2, c, S = lens
        d = (pts - c) / S
        r2 = (d ** 2).sum(1, keepdims=True)
        return c + d / (1 + k1 * r2 + k2 * r2 ** 2) * S

    @staticmethod
    def _distort(pts, lens):
        k1, k2, c, S = lens
        d = (pts - c) / S
        ru = np.linalg.norm(d, axis=1)
        rd = ru.copy()
        for _ in range(60):
            rd = 0.5 * rd + 0.5 * ru * (1 + k1 * rd ** 2 + k2 * rd ** 4)
        return c + d * (rd / np.maximum(ru, 1e-9))[:, None] * S

    # 2. alignment (single resampling from the original pixels)
    def align(self, img):
        c = self.cfg
        kp, des = self.sift.detectAndCompute(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), None)
        if des is None or len(kp) < c["min_inliers"]:
            raise Reject("too few features")
        pairs = cv2.BFMatcher().knnMatch(des, self.gdes, k=2)
        good = [p[0] for p in pairs
                if len(p) == 2 and p[0].distance < c["sift_ratio"] * p[1].distance]
        if len(good) < c["min_inliers"]:
            raise Reject(f"does not match golden board ({len(good)} matches)")
        src = np.float64([kp[m.queryIdx].pt for m in good])
        dst = np.float64([self.gkp[m.trainIdx].pt for m in good])
        lens = self._lens(img.shape)
        if lens:
            src = self._undistort(src, lens)
        cv2.setRNGSeed(0)
        H, inl = cv2.findHomography(src, dst, cv2.RANSAC, c["ransac_px"], maxIters=20000)
        if H is None or inl.sum() < c["min_inliers"]:
            raise Reject("alignment failed")
        inl = inl.ravel().astype(bool)
        proj = cv2.perspectiveTransform(src[inl][None], H)[0]
        err = float(np.median(np.linalg.norm(proj - dst[inl], axis=1)))
        h, w = self.gold.shape[:2]
        spread = float(np.ptp(dst[inl][:, 0]) / w)
        if err > c["max_median_error_px"] or spread < c["min_match_spread"]:
            raise Reject(f"poor alignment (error {err:.1f}px, spread {spread:.2f})")
        top, bottom = self.al["final_crop_rows"]
        full_h = bottom + 42                     # margin used when golden was made
        yy, xx = np.mgrid[-top:full_h - top, 0:w].astype(np.float64)
        pts = np.dstack([xx, yy]).reshape(1, -1, 2)
        pts = cv2.perspectiveTransform(pts, np.linalg.inv(H))[0]
        if lens:
            pts = self._distort(pts, lens)
        mp = pts.reshape(full_h, w, 2).astype(np.float32)
        warped = cv2.remap(img, mp[..., 0], mp[..., 1], cv2.INTER_LANCZOS4)
        info = dict(inliers=int(inl.sum()), error_px=round(err, 2),
                    lens_corrected=bool(lens))
        return warped, info

    # 3. same enhancement as the golden image
    def enhance(self, warped):
        a = self.al
        f = np.clip(warped * np.array(a["white_balance_gain_bgr"]) * 0.97, 0, 255).astype(np.uint8)
        lab = cv2.cvtColor(f, cv2.COLOR_BGR2LAB)
        L = lab[..., 0].copy()
        cl = cv2.createCLAHE(a["clahe_clip"], (12, 6)).apply(L)
        lab[..., 0] = cv2.addWeighted(cl, a["clahe_blend"], L, 1 - a["clahe_blend"], 0)
        f = cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)
        f = cv2.fastNlMeansDenoisingColored(f, None, a["denoise_h"], a["denoise_h"], 7, 21)
        sigma, amount = a["unsharp"]
        f = cv2.addWeighted(f, 1 + amount, cv2.GaussianBlur(f, (0, 0), sigma), -amount, 0)
        top, bottom = a["final_crop_rows"]
        return f[top:bottom]

    # 4. find the real harness in THIS photo, near the reference route
    def pixels(self, img):
        c = self.cfg
        den = cv2.bilateralFilter(img, 7, 35, 5)
        lab = cv2.cvtColor(den, cv2.COLOR_BGR2LAB).astype(np.float32)
        chroma = np.hypot(lab[..., 1] - 128, lab[..., 2] - 128)
        dark = (((lab[..., 0] < c["L_max"]) & (chroma < c["chroma_max"])) * 255).astype(np.uint8)
        hsv = cv2.cvtColor(den, cv2.COLOR_BGR2HSV)
        blue = cv2.inRange(hsv, (95, c["blue_min_sat"], 50), (130, 255, 255))
        return dark, blue

    def find_terminals(self, dark, blue, unchecked=()):
        """A terminal is a solid dark or blue body close to its reference position."""
        c = self.cfg
        solid = cv2.morphologyEx(dark | blue, cv2.MORPH_CLOSE, ellipse(9))
        solid = cv2.morphologyEx(solid, cv2.MORPH_OPEN, ellipse(c["terminal_min_width"]))
        terms, mask = [], np.zeros_like(dark)
        for k, poly in enumerate(self.outline["terminals"], 1):
            ref = np.zeros_like(dark)
            cv2.fillPoly(ref, [np.int32(poly)], 255)
            zone = cv2.dilate(ref, ellipse(2 * c["terminal_search_px"] + 1))
            n, lbl, st, cen = cv2.connectedComponentsWithStats(solid & zone)
            centre = np.mean(poly, axis=0)
            area = float((ref > 0).sum())
            cand = [i for i in range(1, n) if st[i, 4] >= c["terminal_min_area"] * area]
            t = dict(id=f"T{k:02d}", ok=bool(cand), score=0.0, poly=poly,
                     checked=f"T{k:02d}" not in unchecked)
            if not t["checked"]:
                t["ok"] = True
            elif cand:
                i = max(cand, key=lambda i: min(st[i, 4] / area, 1)
                        - np.linalg.norm(cen[i] - centre) / (2 * c["terminal_search_px"]))
                blob = ((lbl == i) * 255).astype(np.uint8)
                cnt = max(cv2.findContours(blob, 0, 2)[0], key=cv2.contourArea)
                t["poly"] = cv2.boxPoints(cv2.minAreaRect(cnt)).astype(int).tolist()
                t["score"] = round(min(st[i, 4] / area, 1.0), 3)
                mask |= blob
            terms.append(t)
        return terms, mask

    def find_wire(self, dark, terminal_mask):
        c = self.cfg
        corridor = cv2.dilate(self.harness, ellipse(2 * c["search_px"] + 1))
        m = cv2.morphologyEx(dark & corridor, cv2.MORPH_CLOSE, ellipse(7))
        m = cv2.morphologyEx(m, cv2.MORPH_OPEN, ellipse(c["min_wire_width"]))
        m |= terminal_mask
        # bridge short gaps (clips, tape, glare) when deciding what is connected
        joined = cv2.dilate(m, ellipse(c["bridge_px"]))
        n, lbl, st, _ = cv2.connectedComponentsWithStats(joined)
        if n < 2:
            return np.zeros_like(m), np.zeros_like(m)
        main = 1 + int(np.argmax(st[1:, 4]))
        near = cv2.dilate(self.harness, ellipse(25)) > 0
        keep = [main]
        for i in range(1, n):
            comp = lbl == i
            long_run = max(st[i, 2], st[i, 3]) >= 200
            if i != main and st[i, 4] >= 1500 and (long_run or near[comp].mean() > 0.5):
                keep.append(i)
        m[~np.isin(lbl, keep)] = 0
        # close the bridged gaps so the highlight does not break at small clips
        closed = cv2.morphologyEx(m, cv2.MORPH_CLOSE, ellipse(c["fill_px"]))
        found = closed & corridor | m
        return self.tidy(found), found

    def tidy(self, m):
        """Drop specks, then join pieces separated by a short gap (clip, tape, glare)."""
        c = self.cfg
        n, lbl, st, _ = cv2.connectedComponentsWithStats(m)
        keep = [i for i in range(1, n) if st[i, 4] >= c["min_piece_area"]]
        m = (np.isin(lbl, keep) * 255).astype(np.uint8)
        if len(keep) < 2:
            return m
        done = lbl == max(keep, key=lambda i: st[i, 4])
        todo = [i for i in keep if not done[lbl == i].any()]
        while todo:
            dist, near = cv2.distanceTransformWithLabels(
                (~done).astype(np.uint8), cv2.DIST_L2, 5, labelType=cv2.DIST_LABEL_PIXEL)
            ys, xs = np.nonzero(done)
            lut = np.zeros((near.max() + 1, 2), int)
            lut[near[ys, xs]] = np.c_[xs, ys]
            best = None
            for i in todo:
                py, px = np.nonzero(lbl == i)
                j = int(np.argmin(dist[py, px]))
                d = dist[py[j], px[j]]
                if best is None or d < best[0]:
                    best = (d, i, (int(px[j]), int(py[j])), tuple(int(v) for v in lut[near[py[j], px[j]]]))
            d, i, a, b = best
            if d > c["link_px"]:
                break
            cv2.line(m, a, b, 255, 7)
            done |= lbl == i
            todo.remove(i)
        return m

    def check_routes(self, wire):
        """Report stretches of the reference route with no wire found nearby."""
        c = self.cfg
        near = cv2.dilate(wire, ellipse(2 * c["route_tolerance_px"] + 1))
        H, W = wire.shape
        boxes, hit, total = [], 0, 0
        for r in self.outline["routes"]:
            p = np.float64(r["points"])
            run = []
            for a, b in zip(p[:-1], p[1:]):
                for t in np.linspace(0, 1, max(int(np.linalg.norm(b - a) / 4), 1), endpoint=False):
                    x, y = np.int32(a + (b - a) * t)
                    found = near[min(max(y, 0), H - 1), min(max(x, 0), W - 1)] > 0
                    total += 1
                    hit += found
                    if not found:
                        run.append((x, y))
                    else:
                        if len(run) * 4 >= c["min_missing_length"]:
                            boxes.append(list(cv2.boundingRect(np.int32(run))))
                        run = []
            if len(run) * 4 >= c["min_missing_length"]:
                boxes.append(list(cv2.boundingRect(np.int32(run))))
        return [[int(v) for v in b] for b in boxes], hit / max(total, 1)

    # 5. outputs
    def render(self, img, wire, boxes, terms):
        a = self.cfg["highlight_opacity"]
        over = img.copy()
        sel = wire > 0
        over[sel] = (img[sel] * (1 - a) + np.array(self.cfg["highlight_bgr"]) * a).astype(np.uint8)
        for t in terms:
            p = np.int32(t["poly"])
            if not t["checked"]:
                cv2.polylines(over, [p], True, (0, 165, 255), 2)
            elif t["ok"]:
                cv2.polylines(over, [p], True, (0, 0, 255), 2)
            else:
                cv2.polylines(over, [p], True, (0, 255, 255), 4)
                x, y = p.min(0)
                cv2.putText(over, t["id"] + " CHECK", (int(x), max(int(y) - 8, 15)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 0), 2)
        for x, y, w, h in boxes:
            cv2.rectangle(over, (x - 12, y - 12), (x + w + 12, y + h + 12), (255, 0, 255), 3)
            cv2.putText(over, "WIRE?", (x - 12, max(y - 18, 15)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 0, 255), 2)
        alpha = cv2.GaussianBlur(wire, (3, 3), 0.7)[..., None] / 255.0
        only = (img * alpha + 255 * (1 - alpha)).astype(np.uint8)
        return over, only

    def run(self, path, outdir):
        img = cv2.imread(str(path))
        if img is None:
            raise Reject("unreadable file")
        self.quality(img)
        warped, info = self.align(img)
        aligned = self.enhance(warped)
        dark, blue = self.pixels(aligned)
        terms, term_mask = self.find_terminals(dark, blue, self.unchecked)
        wire, detected = self.find_wire(dark, term_mask)
        boxes, cov = self.check_routes(detected)
        failed = [t["id"] for t in terms if not t["ok"]]
        ok = not boxes and not failed and cov >= self.cfg["min_coverage"]
        over, only = self.render(aligned, wire, boxes, terms)
        d = outdir / "processed" / f"{path.stem}_{path.suffix[1:].lower()}"
        d.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(d / "1_aligned.png"), aligned)
        cv2.imwrite(str(d / "2_highlight.png"), over)
        cv2.imwrite(str(d / "3_wire_only.png"), only)
        cv2.imwrite(str(d / "4_wire_mask.png"), wire)
        rep = dict(image=path.name, result="NO_ISSUE_FOUND" if ok else "REVIEW",
                   coverage=round(cov, 4), missing_wire_boxes=boxes,
                   terminals_to_check=failed,
                   terminals_not_checked=sorted(self.unchecked),
                   reference="FA Board No. 8", **info,
                   terminals=[{k: t[k] for k in ("id", "score", "ok", "checked")} for t in terms])
        (d / "report.json").write_text(json.dumps(rep, indent=2))
        return rep


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("input", help="image file or folder")
    ap.add_argument("--out", default="output")
    ap.add_argument("--color", choices=["green", "black"], help="highlight colour")
    ap.add_argument("--strict", action="store_true",
                    help="tighter wire check: finds more gaps, raises more false alarms")
    args = ap.parse_args()
    src, out = Path(args.input), Path(args.out)
    if src.is_dir():
        files = sorted(p for p in src.iterdir() if p.suffix.lower() in EXT)
    else:
        files = [src] if src.exists() else []
    if not files:
        sys.exit(f"No images found at {src}")
    pipe = Pipeline()
    if args.color:
        pipe.cfg["highlight_bgr"] = [0, 0, 0] if args.color == "black" else [0, 170, 0]
        if args.color == "black":
            pipe.cfg["highlight_opacity"] = 1.0
    if args.strict:
        pipe.cfg["route_tolerance_px"] = 18
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    for p in files:
        try:
            r = pipe.run(p, out)
            row = [p.name, r["result"], r["coverage"], len(r["missing_wire_boxes"]),
                   " ".join(r["terminals_to_check"]), r["inliers"], r["error_px"],
                   "" if r["lens_corrected"] else "lens correction skipped"]
        except Exception as e:          # one bad file must not stop the batch
            rej = out / "rejected"
            rej.mkdir(exist_ok=True)
            (rej / p.name).write_bytes(p.read_bytes())
            note = str(e) if isinstance(e, Reject) else f"error: {e}"
            row = [p.name, "REJECTED", "", "", "", "", "", note]
        rows.append(row)
        print(" | ".join(str(v) for v in row))
    with open(out / "summary.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["image", "result", "coverage", "missing_wire", "terminals_to_check",
                    "inliers", "error_px", "note"])
        w.writerows(rows)
    print(f"Report: {out / 'summary.csv'}")


if __name__ == "__main__":
    main()
