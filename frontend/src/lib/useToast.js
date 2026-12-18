import { useEffect, useRef, useState } from 'react'

/**
 * Ephemeral toast state shared across pages.
 * showToast(msg, type) displays a message for 3 seconds; rendering lives in
 * components/Toast.jsx so every page speaks the same visual language.
 */
export function useToast() {
  const [toast, setToast] = useState(null)
  const timer = useRef(null)

  const showToast = (msg, type = 'success') => {
    if (timer.current) clearTimeout(timer.current)
    setToast({ msg, type })
    timer.current = setTimeout(() => setToast(null), 3000)
  }

  useEffect(() => () => clearTimeout(timer.current), [])

  return [toast, showToast]
}
