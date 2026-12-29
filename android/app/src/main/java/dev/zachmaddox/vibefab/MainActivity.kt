package dev.zachmaddox.vibefab

import android.Manifest
import android.annotation.SuppressLint
import android.content.Intent
import android.content.res.ColorStateList
import android.content.res.Configuration
import android.graphics.Bitmap
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Message
import android.view.View
import android.view.WindowManager
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.activity.OnBackPressedCallback
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.browser.customtabs.CustomTabsIntent
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.updatePadding
import dev.zachmaddox.vibefab.databinding.ActivityMainBinding
import org.json.JSONObject

class MainActivity : AppCompatActivity(), ServerSettingsBottomSheet.Listener {

    private data class PendingIssueDeepLink(
        val issueNumber: Int,
        val targetRepo: String?,
        val notificationId: Long?,
    )

    private lateinit var binding: ActivityMainBinding
    private lateinit var store: ServerStore

    private var currentServerUrl: String? = null
    private var swipeAllowedByPage: Boolean = true
    private var bridgeReadyForCurrentPage: Boolean = false
    private var hasMainFrameError: Boolean = false
    private var pendingDeepLink: PendingIssueDeepLink? = null

    private val notificationPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { granted ->
        if (granted) {
            syncNotificationPolling()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()

        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)

        store = ServerStore(this)
        HumanAlertNotifier.ensureChannel(this)
        setupInsets()
        setupWebView()
        setupControls()
        setupBackNavigation()
        applyUserPreferences()

        val initialDark =
            (resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK) ==
                Configuration.UI_MODE_NIGHT_YES
        applySystemBarAppearance(initialDark)

        val intentServerUrl = extractDeepLinkFromIntent(intent)
        val savedUrl = intentServerUrl ?: store.activeServerUrl
        if (savedUrl.isNullOrBlank()) {
            showWelcomeState()
        } else {
            loadServer(savedUrl)
            syncNotificationPolling()
            requestNotificationPermissionIfNeeded()
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        val targetServer = extractDeepLinkFromIntent(intent)
        if (!targetServer.isNullOrBlank() &&
            !targetServer.equals(currentServerUrl, ignoreCase = true)
        ) {
            loadServer(targetServer)
        } else if (bridgeReadyForCurrentPage) {
            dispatchPendingDeepLink()
        }
    }

    private fun extractDeepLinkFromIntent(intent: Intent?): String? {
        if (intent == null) return null
        val notifId = intent.getLongExtra(HumanAlertNotifier.EXTRA_NOTIFICATION_ID, -1L)
        val issueNum = intent.getIntExtra(HumanAlertNotifier.EXTRA_ISSUE_NUMBER, -1)
        val repo = intent.getStringExtra(HumanAlertNotifier.EXTRA_TARGET_REPO)
        val serverUrl = intent.getStringExtra(HumanAlertNotifier.EXTRA_SERVER_URL)
        if (issueNum > 0 || notifId > 0L) {
            pendingDeepLink = PendingIssueDeepLink(
                issueNumber = issueNum,
                targetRepo = repo?.takeIf { it.isNotBlank() },
                notificationId = notifId.takeIf { it > 0L },
            )
        }
        return serverUrl?.takeIf { it.isNotBlank() }
    }

    private fun dispatchPendingDeepLink() {
        val target = pendingDeepLink ?: return
        pendingDeepLink = null
        val repoJson = target.targetRepo?.let { JSONObject.quote(it) } ?: "null"
        val notifArg = target.notificationId?.toString() ?: "null"
        val js =
            "(function(){ if (window.__sfOpenIssue) { window.__sfOpenIssue(${target.issueNumber}, $repoJson, $notifArg); } })();"
        binding.webView.evaluateJavascript(js, null)
    }

    private fun requestNotificationPermissionIfNeeded() {
        if (!store.notificationsEnabled) return
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            !HumanAlertNotifier.hasNotificationPermission(this)
        ) {
            notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
        }
    }

    private fun syncNotificationPolling() {
        if (store.notificationsEnabled && !store.activeServerUrl.isNullOrBlank()) {
            NotificationPollWorker.schedule(this)
        } else {
            NotificationPollWorker.cancel(this)
        }
    }

    private fun setupInsets() {
        ViewCompat.setOnApplyWindowInsetsListener(binding.rootContainer) { view, insets ->
            val bars = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.ime(),
            )
            view.updatePadding(
                left = bars.left,
                top = bars.top,
                right = bars.right,
                bottom = bars.bottom,
            )
            insets
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun setupWebView() {
        val jsBridge = VibeFabJsBridge(
            appVersion = BuildConfig.VERSION_NAME,
            onThemeChangedCallback = { isDark -> applySystemBarAppearance(isDark) },
            onOpenServerSettingsCallback = { openServerSettings() },
            onSwipeRefreshToggleCallback = { enabled ->
                swipeAllowedByPage = enabled
                updateSwipeRefreshState()
            },
            onBridgeReadyCallback = {
                bridgeReadyForCurrentPage = true
                binding.fabServerSettings.visibility = View.GONE
                dispatchPendingDeepLink()
            },
            onNotifyHumanNeededCallback = { id, title, message, issueNumber, targetRepo, kind ->
                val serverUrl = currentServerUrl ?: store.activeServerUrl
                if (store.notificationsEnabled && !serverUrl.isNullOrBlank()) {
                    val lastSeen = store.getLastNotifiedId(serverUrl)
                    if (id > lastSeen || kind == "test") {
                        val alert = HumanAlertNotification(
                            id = id,
                            kind = kind,
                            severity = "urgent",
                            targetRepo = targetRepo,
                            issueNumber = issueNumber,
                            title = title,
                            message = message,
                            acknowledged = false,
                            createdAt = "",
                        )
                        if (HumanAlertNotifier.postAlert(this, alert, serverUrl) && id > lastSeen) {
                            store.setLastNotifiedId(serverUrl, id)
                        }
                    }
                }
            },
            onRequestNotificationPermissionCallback = {
                requestNotificationPermissionIfNeeded()
            },
            getNotificationStatusProvider = {
                val enabled = store.notificationsEnabled
                val granted = HumanAlertNotifier.hasNotificationPermission(this)
                JSONObject()
                    .put("enabled", enabled)
                    .put("permissionGranted", granted)
                    .put("backgroundPolling", enabled && !store.activeServerUrl.isNullOrBlank())
                    .toString()
            },
        )

        binding.webView.apply {
            isHorizontalScrollBarEnabled = false
            overScrollMode = View.OVER_SCROLL_NEVER

            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.loadsImagesAutomatically = true
            settings.useWideViewPort = true
            settings.loadWithOverviewMode = false
            settings.textZoom = 100
            settings.setSupportZoom(false)
            settings.builtInZoomControls = false
            settings.displayZoomControls = false
            settings.setSupportMultipleWindows(true)
            settings.javaScriptCanOpenWindowsAutomatically = true
            settings.mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
            settings.userAgentString =
                "${settings.userAgentString} VibeFabAndroid/${BuildConfig.VERSION_NAME}"

            addJavascriptInterface(jsBridge, "VibeFabAndroid")
            addJavascriptInterface(jsBridge, "SoftwareFactoryAndroid")

            webViewClient = object : WebViewClient() {
                override fun onPageStarted(view: WebView?, url: String?, favicon: Bitmap?) {
                    super.onPageStarted(view, url, favicon)
                    hasMainFrameError = false
                    bridgeReadyForCurrentPage = false
                    binding.loadingProgress.visibility = View.VISIBLE
                    binding.errorOverlay.visibility = View.GONE
                    binding.welcomeOverlay.visibility = View.GONE
                }

                override fun onPageFinished(view: WebView?, url: String?) {
                    super.onPageFinished(view, url)
                    binding.loadingProgress.visibility = View.GONE
                    binding.swipeRefresh.isRefreshing = false
                    if (!hasMainFrameError && !bridgeReadyForCurrentPage) {
                        // Show compact fallback server switcher & inject mobile compat layout +
                        // theme sync when connected to an older/un-restarted dashboard server.
                        binding.fabServerSettings.visibility = View.VISIBLE
                        view?.let { injectLegacyMobileCompat(it) }
                    }
                }

                override fun shouldOverrideUrlLoading(
                    view: WebView?,
                    request: WebResourceRequest?,
                ): Boolean {
                    val targetUrl = request?.url?.toString() ?: return false
                    val serverUrl = currentServerUrl
                    if (serverUrl != null && UrlHelper.isSameServerOrigin(targetUrl, serverUrl)) {
                        return false
                    }
                    openExternalUrl(targetUrl)
                    return true
                }

                override fun onReceivedError(
                    view: WebView?,
                    request: WebResourceRequest?,
                    error: WebResourceError?,
                ) {
                    super.onReceivedError(view, request, error)
                    if (request?.isForMainFrame == true) {
                        hasMainFrameError = true
                        binding.swipeRefresh.isRefreshing = false
                        binding.loadingProgress.visibility = View.GONE
                        val description = error?.description?.toString().orEmpty()
                            .ifBlank { "Connection failed" }
                        showErrorState(
                            url = currentServerUrl ?: request.url.toString(),
                            detail = description,
                        )
                    }
                }
            }

            webChromeClient = object : WebChromeClient() {
                override fun onProgressChanged(view: WebView?, newProgress: Int) {
                    super.onProgressChanged(view, newProgress)
                    if (newProgress in 1..99) {
                        binding.loadingProgress.visibility = View.VISIBLE
                        binding.loadingProgress.setProgressCompat(newProgress, true)
                    } else {
                        binding.loadingProgress.visibility = View.GONE
                    }
                }

                override fun onCreateWindow(
                    view: WebView?,
                    isDialog: Boolean,
                    isUserGesture: Boolean,
                    resultMsg: Message?,
                ): Boolean {
                    val hit = view?.hitTestResult
                    val targetUrl = hit?.extra
                    if (!targetUrl.isNullOrBlank()) {
                        openExternalUrl(targetUrl)
                        return false
                    }
                    // Fallback: capture URL opened via window.open(..., '_blank')
                    val tempWebView = WebView(this@MainActivity).apply {
                        webViewClient = object : WebViewClient() {
                            override fun shouldOverrideUrlLoading(
                                v: WebView?,
                                req: WebResourceRequest?,
                            ): Boolean {
                                req?.url?.toString()?.let { openExternalUrl(it) }
                                destroy()
                                return true
                            }
                        }
                    }
                    val transport = resultMsg?.obj as? WebView.WebViewTransport
                    transport?.webView = tempWebView
                    resultMsg?.sendToTarget()
                    return true
                }
            }
        }
    }

    private fun setupControls() {
        binding.swipeRefresh.setOnChildScrollUpCallback { _, _ ->
            !swipeAllowedByPage || !store.pullToRefreshEnabled || binding.webView.scrollY > 0
        }

        binding.swipeRefresh.setOnRefreshListener {
            val url = currentServerUrl
            if (url.isNullOrBlank()) {
                binding.swipeRefresh.isRefreshing = false
            } else {
                binding.webView.reload()
            }
        }

        binding.btnWelcomeConnect.setOnClickListener { openServerSettings() }
        binding.btnErrorServerSettings.setOnClickListener { openServerSettings() }
        binding.btnErrorRetry.setOnClickListener {
            currentServerUrl?.let { loadServer(it) } ?: openServerSettings()
        }
        binding.fabServerSettings.setOnClickListener { openServerSettings() }
    }

    private fun setupBackNavigation() {
        onBackPressedDispatcher.addCallback(
            this,
            object : OnBackPressedCallback(true) {
                override fun handleOnBackPressed() {
                    if (binding.welcomeOverlay.visibility == View.VISIBLE ||
                        binding.errorOverlay.visibility == View.VISIBLE
                    ) {
                        isEnabled = false
                        onBackPressedDispatcher.onBackPressed()
                        return
                    }

                    binding.webView.evaluateJavascript(
                        "(function(){ return window.__sfHandleBack ? Boolean(window.__sfHandleBack()) : false; })()",
                    ) { result ->
                        if (result == "true") return@evaluateJavascript
                        if (binding.webView.canGoBack()) {
                            binding.webView.goBack()
                        } else {
                            isEnabled = false
                            onBackPressedDispatcher.onBackPressed()
                        }
                    }
                }
            },
        )
    }

    private fun applyUserPreferences() {
        if (store.keepScreenAwake) {
            window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        } else {
            window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }
        updateSwipeRefreshState()
    }

    private fun updateSwipeRefreshState() {
        binding.swipeRefresh.isEnabled = store.pullToRefreshEnabled && swipeAllowedByPage
    }

    private fun applySystemBarAppearance(isDark: Boolean) {
        val barColor = if (isDark) Color.parseColor("#171A20") else Color.parseColor("#FFFFFF")
        val fabBg = if (isDark) Color.parseColor("#1C2028") else Color.parseColor("#FFFFFF")
        val fabFg = if (isDark) Color.parseColor("#F1F3F7") else Color.parseColor("#15171C")
        binding.rootContainer.setBackgroundColor(barColor)
        binding.fabServerSettings.backgroundTintList = ColorStateList.valueOf(fabBg)
        binding.fabServerSettings.imageTintList = ColorStateList.valueOf(fabFg)
        val controller = WindowCompat.getInsetsController(window, window.decorView)
        controller.isAppearanceLightStatusBars = !isDark
        controller.isAppearanceLightNavigationBars = !isDark
    }

    private fun injectLegacyMobileCompat(webView: WebView) {
        val script = """
            (function() {
              try {
                var vp = document.querySelector('meta[name="viewport"]');
                if (!vp) {
                  vp = document.createElement('meta');
                  vp.name = 'viewport';
                  document.head.appendChild(vp);
                }
                vp.content = 'width=device-width, initial-scale=1.0, maximum-scale=1.0, viewport-fit=cover';

                if (!document.getElementById('sf-android-compat')) {
                  var style = document.createElement('style');
                  style.id = 'sf-android-compat';
                  style.textContent = [
                    'html,body,#root,.app-shell{width:100%!important;max-width:100%!important;overflow-x:clip!important;-webkit-text-size-adjust:100%!important;}',
                    '@media (max-width:780px){',
                    '.topbar{position:static!important;height:auto!important;padding:10px 12px!important;flex-wrap:wrap!important;gap:8px!important;max-width:100%!important;}',
                    '.topbar-left{width:100%!important;min-width:0!important;flex-wrap:wrap!important;justify-content:space-between!important;gap:6px!important;}',
                    '.topbar-controls{width:100%!important;min-width:0!important;flex-shrink:1!important;flex-wrap:wrap!important;gap:6px!important;}',
                    '.repo-switcher-btn,.repo-pill{max-width:100%!important;min-width:0!important;overflow:hidden!important;}',
                    '.topbar-controls .select{min-width:0!important;max-width:100%!important;flex:1 1 130px!important;}',
                    '.topbar-controls .btn{padding:6px 10px!important;font-size:12.5px!important;}',
                    '.topbar-controls .btn-icon{padding:6px!important;}',
                    '.subnav{position:sticky!important;top:0!important;z-index:25!important;padding:0 8px!important;max-width:100%!important;overflow-x:auto!important;scrollbar-width:none!important;}',
                    '.subnav::-webkit-scrollbar{display:none!important;}',
                    '.nav-tabs{flex-shrink:0!important;gap:2px!important;}',
                    '.nav-tab{white-space:nowrap!important;flex-shrink:0!important;padding:10px!important;font-size:12.5px!important;}',
                    '.subnav-meta{display:none!important;}',
                    '.main-content{min-width:0!important;max-width:100%!important;padding:12px 12px 28px!important;}',
                    '.kpi-strip{grid-template-columns:repeat(2,minmax(0,1fr))!important;gap:8px!important;}',
                    '.kpi-card{min-width:0!important;padding:10px 11px!important;}',
                    '.kpi-value{font-size:20px!important;flex-wrap:wrap!important;gap:4px!important;}',
                    '.toolbar-group{width:100%!important;min-width:0!important;gap:6px!important;}',
                    '.search-wrap,.search-wrap .input{width:100%!important;flex:1 1 100%!important;}',
                    '.board-grid,.board-grid.with-done{width:100%!important;max-width:100%!important;grid-template-columns:none!important;grid-auto-flow:column!important;grid-auto-columns:minmax(272px,84vw)!important;scroll-snap-type:x proximity!important;overscroll-behavior-x:contain!important;}',
                    '.board-col{scroll-snap-align:start!important;min-height:320px!important;min-width:0!important;}',
                    '.dag-layout>*,.monitor-grid>*,.history-layout>*,.panel,.dag-canvas-card,.dag-inspector{min-width:0!important;max-width:100%!important;}',
                    '.panel-header{flex-wrap:wrap!important;align-items:flex-start!important;padding:11px 12px!important;gap:8px!important;}',
                    '.panel-header>*:first-child{flex:1 1 200px!important;min-width:min(100%,200px)!important;}',
                    '.panel-header>*:not(:first-child){flex:0 1 auto!important;max-width:100%!important;flex-wrap:wrap!important;text-align:left!important;}',
                    '.panel-header svg{flex-shrink:0!important;}',
                    '.panel-title{line-height:1.35!important;overflow-wrap:anywhere!important;white-space:normal!important;}',
                    '.progress-hero-top>*:first-child{flex:1 1 180px!important;min-width:min(100%,180px)!important;}',
                    '.progress-hero-top>*{max-width:100%!important;flex-wrap:wrap!important;}',
                    '.activity-row{flex-direction:column!important;align-items:stretch!important;gap:4px!important;}',
                    '.activity-left{flex-wrap:wrap!important;overflow:visible!important;}',
                    '.activity-label,.activity-detail{white-space:normal!important;overflow-wrap:anywhere!important;}',
                    '.activity-right{justify-content:flex-end!important;}',
                    '.event-accordion-head,.event-accordion-head>*{flex-wrap:wrap!important;min-width:0!important;max-width:100%!important;}',
                    '.active-strip-info{width:100%!important;flex-wrap:wrap!important;gap:6px!important;}',
                    '.active-strip-title{white-space:normal!important;flex:1 1 180px!important;}',
                    '.drawer-panel{width:100vw!important;max-width:100vw!important;border-left:none!important;}',
                    '.modal-backdrop{padding:10px!important;}',
                    '.modal-panel{max-width:100%!important;max-height:92vh!important;}',
                    '.repos-dir-bar{flex-direction:column!important;align-items:stretch!important;}',
                    '.stage-stepper{grid-template-columns:repeat(2,minmax(0,1fr))!important;}',
                    '.budget-grid{grid-template-columns:1fr!important;}',
                    '}'
                  ].join('');
                  document.head.appendChild(style);
                }

                var syncTheme = function() {
                  var t = document.documentElement.getAttribute('data-theme') || 'light';
                  var bridge = window.VibeFabAndroid || window.SoftwareFactoryAndroid;
                  if (bridge && bridge.onThemeChanged) {
                    bridge.onThemeChanged(t);
                  }
                };
                syncTheme();
                if (!window.__sfThemeObserver) {
                  window.__sfThemeObserver = new MutationObserver(syncTheme);
                  window.__sfThemeObserver.observe(document.documentElement, {
                    attributes: true,
                    attributeFilter: ['data-theme']
                  });
                }
              } catch (e) {}
            })();
        """.trimIndent()
        webView.evaluateJavascript(script, null)
    }

    private fun showWelcomeState() {
        binding.welcomeOverlay.visibility = View.VISIBLE
        binding.errorOverlay.visibility = View.GONE
        binding.fabServerSettings.visibility = View.GONE
        binding.loadingProgress.visibility = View.GONE
        binding.swipeRefresh.isRefreshing = false
    }

    private fun showErrorState(url: String, detail: String) {
        binding.txtErrorUrl.text = url
        binding.txtErrorDetail.text = detail
        binding.errorOverlay.visibility = View.VISIBLE
        binding.welcomeOverlay.visibility = View.GONE
        binding.fabServerSettings.visibility = View.GONE
    }

    private fun loadServer(url: String) {
        currentServerUrl = url
        hasMainFrameError = false
        bridgeReadyForCurrentPage = false
        binding.welcomeOverlay.visibility = View.GONE
        binding.errorOverlay.visibility = View.GONE
        binding.fabServerSettings.visibility = View.GONE
        binding.webView.loadUrl(url)
    }

    private fun openServerSettings() {
        if (supportFragmentManager.findFragmentByTag(ServerSettingsBottomSheet.TAG) != null) {
            return
        }
        ServerSettingsBottomSheet().show(supportFragmentManager, ServerSettingsBottomSheet.TAG)
    }

    private fun openExternalUrl(url: String) {
        val uri = try {
            Uri.parse(url)
        } catch (_: Exception) {
            return
        }
        val scheme = uri.scheme?.lowercase()
        if (scheme != "http" && scheme != "https") return

        try {
            CustomTabsIntent.Builder()
                .setShowTitle(true)
                .build()
                .launchUrl(this, uri)
        } catch (_: Exception) {
            runCatching {
                startActivity(Intent(Intent.ACTION_VIEW, uri))
            }
        }
    }

    override fun onServerSelected(server: SavedServer) {
        loadServer(server.url)
        syncNotificationPolling()
        requestNotificationPermissionIfNeeded()
    }

    override fun onPreferencesChanged() {
        applyUserPreferences()
        syncNotificationPolling()
    }

    override fun onClearCacheRequested() {
        binding.webView.clearCache(true)
        currentServerUrl?.let { loadServer(it) }
    }

    override fun onRequestNotificationPermission() {
        requestNotificationPermissionIfNeeded()
    }

    override fun onCheckAlertsNowRequested() {
        if (store.notificationsEnabled && !store.activeServerUrl.isNullOrBlank()) {
            NotificationPollWorker.triggerImmediateCheck(this)
        }
    }

    override fun onResume() {
        super.onResume()
        binding.webView.onResume()
    }

    override fun onPause() {
        binding.webView.onPause()
        super.onPause()
    }

    override fun onStop() {
        super.onStop()
        syncNotificationPolling()
    }

    override fun onDestroy() {
        binding.webView.apply {
            stopLoading()
            removeJavascriptInterface("VibeFabAndroid")
            removeJavascriptInterface("SoftwareFactoryAndroid")
            destroy()
        }
        super.onDestroy()
    }
}
