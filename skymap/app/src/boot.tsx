// The app code (React, Aladin Lite, the panels): a separate chunk that main.tsx loads after it starts the data.
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import App from './App.tsx'

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
