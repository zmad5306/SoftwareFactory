package com.softwarefactory.app

import android.annotation.SuppressLint
import android.content.Intent
import android.content.res.Configuration
import android.graphics.Bitmap
import android.graphics.Color
import android.net.Uri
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
import androidx.appcompat.app.AppCompatActivity
import androidx.browser.customtabs.CustomTabsIntent
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.updatePadding
import com.softwarefactory.app.databinding.ActivityMainBinding

class MainActivity : AppCompatActivity(), ServerSettingsBottomSheet.Listener {

    private lateinit var binding: ActivityMainBinding
    private lateinit var store: ServerStore

    private var currentServerUrl: String? = null
    private var swipeAllowedByPage: Boolean = true
    private var bridgeReadyForCurrentPage: Boolean = false
    private var hasMainFrameError: Boolean = false

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()

        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)

        store = ServerStore(this)
        setupInsets()
        setupWebView()
        setupControls()
        setupBackNavigation()
        applyUserPreferences()

        val initialDark =
            (resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK) ==
                Configuration.UI_MODE_NIGHT_YES
        applySystemBarAppearance(initialDark)

        val savedUrl = store.activeServerUrl
        if (savedUrl.isNullOrBlank()) {
            showWelcomeState()
        } else {
            loadServer(savedUrl)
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
        val jsBridge = SoftwareFactoryJsBridge(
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
            },
        )

        binding.webView.apply {
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.loadsImagesAutomatically = true
            settings.useWideViewPort = true
            settings.loadWithOverviewMode = true
            settings.setSupportZoom(false)
            settings.builtInZoomControls = false
            settings.displayZoomControls = false
            settings.setSupportMultipleWindows(true)
            settings.javaScriptCanOpenWindowsAutomatically = true
            settings.mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
            settings.userAgentString =
                "${settings.userAgentString} SoftwareFactoryAndroid/${BuildConfig.VERSION_NAME}"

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
                        // Show subtle fallback server switcher if connected to an older dashboard build.
                        binding.fabServerSettings.visibility = View.VISIBLE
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
        binding.rootContainer.setBackgroundColor(barColor)
        val controller = WindowCompat.getInsetsController(window, window.decorView)
        controller.isAppearanceLightStatusBars = !isDark
        controller.isAppearanceLightNavigationBars = !isDark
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
    }

    override fun onPreferencesChanged() {
        applyUserPreferences()
    }

    override fun onClearCacheRequested() {
        binding.webView.clearCache(true)
        currentServerUrl?.let { loadServer(it) }
    }

    override fun onResume() {
        super.onResume()
        binding.webView.onResume()
    }

    override fun onPause() {
        binding.webView.onPause()
        super.onPause()
    }

    override fun onDestroy() {
        binding.webView.apply {
            stopLoading()
            removeJavascriptInterface("SoftwareFactoryAndroid")
            destroy()
        }
        super.onDestroy()
    }
}
