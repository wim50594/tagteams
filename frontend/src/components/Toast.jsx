export default function Toast({ toast }) {
  if (!toast) return null
  const isError = toast.type === 'error'
  return (
    <div
      role="status"
      className={`fixed top-4 right-4 z-50 px-4 py-3 rounded-xl shadow-lg text-sm font-semibold text-white
        ${isError ? 'bg-red-600' : 'bg-emerald-600'}`}
    >
      {isError ? '⚠ ' : '✓ '}{toast.msg}
    </div>
  )
}
