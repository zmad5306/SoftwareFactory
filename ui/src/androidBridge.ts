export interface AndroidNotificationStatus {
  enabled: boolean
  permissionGranted: boolean
  backgroundPolling: boolean
}

export interface VibeFabAndroidBridge {
  onThemeChanged?: (theme: 'light' | 'dark') => void
  openServerSettings?: () => void
  setSwipeRefreshEnabled?: (enabled: boolean) => void
  getAppVersion?: () => string
  onBridgeReady?: () => void
  notifyHumanNeeded?: (
    id: number,
    title: string,
    message: string,
    issueNumber: number,
    targetRepo: string,
    kind: string,
  ) => void
  requestNotificationPermission?: () => void
  getNotificationStatus?: () => string
}

export type SoftwareFactoryAndroidBridge = VibeFabAndroidBridge

declare global {
  interface Window {
    VibeFabAndroid?: VibeFabAndroidBridge
    SoftwareFactoryAndroid?: VibeFabAndroidBridge
    __sfHandleBack?: () => boolean
    __sfOpenIssue?: (
      issueNumber: number,
      targetRepo?: string | null,
      notificationId?: number | null,
    ) => void
  }
}

export function getAndroidBridge(): VibeFabAndroidBridge | undefined {
  if (typeof window === 'undefined') return undefined
  return window.VibeFabAndroid ?? window.SoftwareFactoryAndroid
}

export function isAndroidApp(): boolean {
  return Boolean(getAndroidBridge())
}

export function notifyAndroidTheme(theme: 'light' | 'dark'): void {
  const meta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]')
  if (meta) {
    meta.content = theme === 'dark' ? '#171a20' : '#ffffff'
  }
  try {
    getAndroidBridge()?.onThemeChanged?.(theme)
  } catch {
    // Ignore bridge errors outside Android WebView.
  }
}

export function setAndroidSwipeRefreshEnabled(enabled: boolean): void {
  try {
    getAndroidBridge()?.setSwipeRefreshEnabled?.(enabled)
  } catch {
    // Ignore bridge errors outside Android WebView.
  }
}

export function openAndroidServerSettings(): void {
  try {
    getAndroidBridge()?.openServerSettings?.()
  } catch {
    // Ignore bridge errors outside Android WebView.
  }
}

export function notifyAndroidBridgeReady(): void {
  try {
    getAndroidBridge()?.onBridgeReady?.()
  } catch {
    // Ignore bridge errors outside Android WebView.
  }
}

export function notifyAndroidHumanNeeded(params: {
  id: number
  title: string
  message: string
  issueNumber: number | null
  targetRepo: string
  kind: string
}): void {
  try {
    getAndroidBridge()?.notifyHumanNeeded?.(
      params.id,
      params.title,
      params.message,
      params.issueNumber ?? -1,
      params.targetRepo || '',
      params.kind || 'needs_human',
    )
  } catch {
    // Ignore bridge errors outside Android WebView.
  }
}

export function requestAndroidNotificationPermission(): void {
  try {
    getAndroidBridge()?.requestNotificationPermission?.()
  } catch {
    // Ignore bridge errors outside Android WebView.
  }
}

export function getAndroidNotificationStatus(): AndroidNotificationStatus | null {
  try {
    const raw = getAndroidBridge()?.getNotificationStatus?.()
    if (!raw) return null
    const parsed = JSON.parse(raw) as Partial<AndroidNotificationStatus>
    return {
      enabled: Boolean(parsed.enabled),
      permissionGranted: Boolean(parsed.permissionGranted),
      backgroundPolling: Boolean(parsed.backgroundPolling),
    }
  } catch {
    return null
  }
}
