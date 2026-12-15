import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App.tsx'
import { ThemeProvider } from './contexts/ThemeContext'
import { SessionProvider } from './context/SessionContext'
import { TourProvider } from './components/tour/TourContext'

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ThemeProvider>
      <SessionProvider>
        <TourProvider>
          <App />
        </TourProvider>
      </SessionProvider>
    </ThemeProvider>
  </StrictMode>,
)
