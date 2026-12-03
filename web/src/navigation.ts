import { useEffect } from 'react'

export const WORKBENCH_NAVIGATION_EVENT = 'dybot:before-navigation'

export function requestWorkbenchNavigation(): boolean {
  const event = new Event(WORKBENCH_NAVIGATION_EVENT, { cancelable: true })
  window.dispatchEvent(event)
  return !event.defaultPrevented
}

export function useUnsavedChangesGuard(hasChanges: boolean, message: string) {
  useEffect(() => {
    if (!hasChanges) return
    const confirmNavigation = (event: Event) => {
      if (!window.confirm(message)) event.preventDefault()
    }
    const confirmUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault()
      event.returnValue = true
    }
    window.addEventListener(WORKBENCH_NAVIGATION_EVENT, confirmNavigation)
    window.addEventListener('beforeunload', confirmUnload)
    return () => {
      window.removeEventListener(WORKBENCH_NAVIGATION_EVENT, confirmNavigation)
      window.removeEventListener('beforeunload', confirmUnload)
    }
  }, [hasChanges, message])
}
