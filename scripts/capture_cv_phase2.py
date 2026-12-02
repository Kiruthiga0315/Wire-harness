"""Capture full-resolution baseline or current engineering outputs.

Run from the repository root with PYTHONPATH=backend and an output directory.
For historical capture, point PYTHONPATH at the archived pre-change app tree.
"""

import base64
import csv
import hashlib
import sys
from pathlib import Path
from time import perf_counter

import cv2
import numpy as np
from skimage.morphology import skeletonize

from app.schemas.feature_extraction import FeatureExtractionRequest
from app.services.feature_extraction_service import FeatureExtractionService
from app.services.image_preprocessing_service import ImagePreprocessingService
from app.services.harness_graph_service import HarnessGraphService
from app.services.harness_segmentation_service import HarnessSegmentationService

DEST = Path(sys.argv[1])
DEST.mkdir(parents=True, exist_ok=True)
records = []
class Segmentation(HarnessSegmentationService):
    def _build_raw_foreground_mask(self, **kwargs):
        start = perf_counter()
        result = super()._build_raw_foreground_mask(**kwargs)
        mask('raw_foreground', result[0], start)
        return result

    def _suppress_text_and_board_clutter(self, *args, **kwargs):
        mask('morphology_before_filter', args[0])
        start = perf_counter()
        result = super()._suppress_text_and_board_clutter(*args, **kwargs)
        mask('component_filter', result[0], start)
        return result

    def _prune_skeleton(self, skeleton, *args, **kwargs):
        mask('segmentation_raw_skeleton', skeleton)
        start = perf_counter()
        pruned = super()._prune_skeleton(skeleton, *args, **kwargs)
        mask('segmentation_pruned_skeleton', pruned, start)
        return pruned

    def segment(self, image, **kwargs):
        start = perf_counter()
        if 'diagnostics' in super().segment.__annotations__:
            kwargs['diagnostics'] = lambda name, image, start: mask(name, image, start)
        result = super().segment(image, **kwargs)
        mask('final_mask', result.binary_mask, start)
        return result

class Graph(HarnessGraphService):
    def analyse(self, mask_image, **kwargs):
        start = perf_counter()
        mask('graph_raw_skeleton', skeletonize(mask_image > 0).astype(np.uint8) * 255)
        result = super().analyse(mask_image, **kwargs)
        mask('graph_computational_skeleton', result.skeleton_image, start)
        return result

class Preprocessing(ImagePreprocessingService):
    def preprocess(self, image, **kwargs):
        start = perf_counter()
        result = super().preprocess(image, **kwargs)
        mask('preprocessed', result.preprocessed_image, start)
        return result

def mask(stage, image, start=None):
    elapsed = round((perf_counter() - start) * 1000, 2) if start else None
    cv2.imwrite(str(folder / (stage + '.png')), image)
    row = [folder.name, stage, str(image.shape), image.dtype, elapsed, '', '', '', '']
    if image.ndim == 2:
        _, _, stats, _ = cv2.connectedComponentsWithStats((image > 0).astype(np.uint8), connectivity=8)
        row[5:] = [str(np.unique(image).tolist()), int(np.count_nonzero(image)), len(stats) - 1,
                   '|'.join(map(str, sorted(stats[1:, cv2.CC_STAT_AREA].tolist(), reverse=True)))]
    records.append(row)

paths = {
    'sample': Path('data/test_images/harness_sample_01.jpeg'),
    'board': Path('images_001/001/001_01_board_crop.png'),
}
svc = FeatureExtractionService(segmentation_service=Segmentation(), graph_service=Graph(), preprocessing_service=Preprocessing())
summary = []
for name, path in [*paths.items(), ('blank', None)]:
    folder = DEST / name
    folder.mkdir(exist_ok=True)
    image = cv2.imread(str(path)) if path else np.full((240, 500, 3), 245, dtype=np.uint8)
    mask('original', image)
    result = svc.extract_features(image, config=FeatureExtractionRequest())
    for field in ('computational_skeleton', 'binary_mask', 'isolated_harness', 'contour_visualization', 'skeleton_visualization',
                  'endpoints_junctions_visualization', 'branch_paths_visualization'):
        value = getattr(result.visualizations, field)
        if value:
            (folder / f'{field}.png').write_bytes(base64.b64decode(value.split(',', 1)[1]))
    sk = result.skeleton_features
    row = [name, hashlib.sha256(path.read_bytes()).hexdigest() if path else '', result.processing_state,
           len(sk.endpoint_candidates), len(sk.junction_candidates), len(sk.branches), sk.skeleton_pixel_count, result.processing_time_ms]
    summary.append(row)
    print(row, flush=True)
with (DEST / 'stages.csv').open('w', newline='') as handle:
    writer = csv.writer(handle)
    writer.writerow(['case','stage','shape','dtype','ms','values','foreground_pixels','component_count','component_areas_descending'])
    writer.writerows(records)
with (DEST / 'summary.csv').open('w', newline='') as handle:
    writer = csv.writer(handle)
    writer.writerow(['case','sha256','state','endpoints','junctions','branches','skeleton_pixels','total_ms'])
    writer.writerows(summary)
