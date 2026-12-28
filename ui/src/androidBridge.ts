export interface SoftwareFactoryAndroidBridge {
  onThemeChanged?: (theme: 'light' | 'dark') => void
  openServerSettings?: () => void
  setSwipeRefreshEnabled?: (enabled: boolean) => void
  getAppVersion?: () => string
  onBridgeReady?: () => void
}

declare global {
  interface Window {
    SoftwareFactoryAndroid?: SoftwareFactoryAndroidBridge
    __sfHandleBack?: () => boolean
  }
}

export function getAndroidBridge(): SoftwareFactoryAndroidBridge | undefined {
  return typeof window !== 'undefined' ? window.SoftwareFactoryAndroid : undefined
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
