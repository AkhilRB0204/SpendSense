import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './style.css'  // ← Changed from index.css
import App from './App.jsx'
import ColdStartBanner from './ColdStartBanner.jsx'
import { installColdStart } from './services/coldStart'

// Before anything renders: every API request now shows the wake-up banner and retries while the
// free-plan server starts (services/coldStart.js)
installColdStart()

createRoot(document.getElementById('root')).render(
  <StrictMode>
    <ColdStartBanner />
    <App />
  </StrictMode>,
)