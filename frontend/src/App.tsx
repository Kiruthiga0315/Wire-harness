import { Navigate, Route, Routes } from 'react-router-dom'
import { InspectionProvider } from './context/InspectionContext'
import { AppShell } from './layouts/AppShell'
import { CamerasPage } from './pages/CamerasPage'
import { ComingSoonPage } from './pages/ComingSoonPage'
import { DashboardPage } from './pages/DashboardPage'
import { EngineeringViewPage } from './pages/EngineeringViewPage'
import { LiveInspectionPage } from './pages/LiveInspectionPage'
import { ModelsPage } from './pages/ModelsPage'
import { ReportsPage } from './pages/PersistedReportsPage'

export default function App() {
  return (
    <InspectionProvider>
      <Routes>
        <Route element={<AppShell />}>
          <Route index element={<DashboardPage />} />
          <Route path="inspection" element={<LiveInspectionPage />} />
          <Route path="live" element={<Navigate replace to="/inspection" />} />
          <Route path="engineering" element={<EngineeringViewPage />} />
          <Route path="models" element={<ModelsPage />} />
          <Route path="cameras" element={<CamerasPage />} />
          <Route path="reports" element={<ReportsPage />} />
          <Route path="checkpoints" element={<Navigate replace to="/models" />} />
          <Route path="golden" element={<Navigate replace to="/models" />} />
          <Route path="measurements" element={<Navigate replace to="/inspection" />} />
          <Route path="calibration" element={<Navigate replace to="/models" />} />
          <Route path="history" element={<ReportsPage history />} />
          <Route path="settings" element={<ComingSoonPage title="System Settings" description="Configure local station preferences and future integrations." />} />
          <Route path="*" element={<ComingSoonPage title="Page Not Found" description="The requested inspection module does not exist." />} />
        </Route>
      </Routes>
    </InspectionProvider>
  )
}
