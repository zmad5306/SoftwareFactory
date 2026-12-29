package com.softwarefactory.app

import android.os.Bundle
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import androidx.core.content.ContextCompat
import com.google.android.material.bottomsheet.BottomSheetBehavior
import com.google.android.material.bottomsheet.BottomSheetDialog
import com.google.android.material.bottomsheet.BottomSheetDialogFragment
import com.softwarefactory.app.databinding.BottomSheetServerSettingsBinding
import com.softwarefactory.app.databinding.ItemSavedServerBinding
import java.util.concurrent.Executors

class ServerSettingsBottomSheet : BottomSheetDialogFragment() {

    interface Listener {
        fun onServerSelected(server: SavedServer)
        fun onPreferencesChanged()
        fun onClearCacheRequested()
        fun onRequestNotificationPermission()
        fun onCheckAlertsNowRequested()
    }

    private var _binding: BottomSheetServerSettingsBinding? = null
    private val binding get() = _binding!!

    private lateinit var store: ServerStore
    private val executor = Executors.newSingleThreadExecutor()
    private var lastVerified: ConnectionCheckResult.Success? = null

    override fun onCreateView(
        inflater: LayoutInflater,
        container: ViewGroup?,
        savedInstanceState: Bundle?,
    ): View {
        _binding = BottomSheetServerSettingsBinding.inflate(inflater, container, false)
        return binding.root
    }

    override fun onViewCreated(view: View, savedInstanceState: Bundle?) {
        super.onViewCreated(view, savedInstanceState)
        store = ServerStore(requireContext())

        (dialog as? BottomSheetDialog)?.behavior?.apply {
            state = BottomSheetBehavior.STATE_EXPANDED
            skipCollapsed = true
        }

        val currentUrl = store.activeServerUrl
        if (!currentUrl.isNullOrBlank()) {
            binding.edtServerUrl.setText(currentUrl)
            val existing = store.getSavedServers().firstOrNull { it.url.equals(currentUrl, true) }
            if (existing != null && existing.label != UrlHelper.displayHost(existing.url)) {
                binding.edtServerLabel.setText(existing.label)
            }
        }

        binding.switchHumanAlerts.isChecked = store.notificationsEnabled
        binding.switchKeepAwake.isChecked = store.keepScreenAwake
        binding.switchPullToRefresh.isChecked = store.pullToRefreshEnabled
        binding.txtAppVersion.text =
            "SoftwareFactory Android v${BuildConfig.VERSION_NAME} (${BuildConfig.VERSION_CODE})"
        refreshNotificationStatusUi()

        binding.chipPresetEmulator.setOnClickListener {
            binding.edtServerUrl.setText("http://10.0.2.2:8420")
            binding.edtServerLabel.setText("Android Emulator")
            binding.tilServerUrl.error = null
            runConnectionTest()
        }

        binding.chipPresetLocalhost.setOnClickListener {
            binding.edtServerUrl.setText("http://127.0.0.1:8420")
            binding.edtServerLabel.setText("ADB / Localhost")
            binding.tilServerUrl.error = null
            runConnectionTest()
        }

        binding.btnTestConnection.setOnClickListener {
            runConnectionTest()
        }

        binding.btnConnect.setOnClickListener {
            val rawUrl = binding.edtServerUrl.text?.toString().orEmpty()
            val normalized = UrlHelper.normalizeServerUrl(rawUrl)
            if (normalized == null) {
                binding.tilServerUrl.error = getString(R.string.error_invalid_url)
                return@setOnClickListener
            }
            binding.tilServerUrl.error = null
            val verified = lastVerified?.takeIf { it.normalizedUrl.equals(normalized, true) }
            val saved = store.upsertServer(
                url = normalized,
                label = binding.edtServerLabel.text?.toString(),
                lastRepo = verified?.targetRepo,
                demoMode = verified?.demoMode,
            )
            (activity as? Listener)?.onServerSelected(saved)
            dismiss()
        }

        binding.switchHumanAlerts.setOnCheckedChangeListener { _, isChecked ->
            store.notificationsEnabled = isChecked
            (activity as? Listener)?.onPreferencesChanged()
            if (isChecked && !HumanAlertNotifier.hasNotificationPermission(requireContext())) {
                (activity as? Listener)?.onRequestNotificationPermission()
            }
            refreshNotificationStatusUi()
        }

        binding.btnGrantNotifPermission.setOnClickListener {
            (activity as? Listener)?.onRequestNotificationPermission()
        }

        binding.btnCheckAlertsNow.setOnClickListener {
            (activity as? Listener)?.onCheckAlertsNowRequested()
            dismiss()
        }

        binding.switchKeepAwake.setOnCheckedChangeListener { _, isChecked ->
            store.keepScreenAwake = isChecked
            (activity as? Listener)?.onPreferencesChanged()
        }

        binding.switchPullToRefresh.setOnCheckedChangeListener { _, isChecked ->
            store.pullToRefreshEnabled = isChecked
            (activity as? Listener)?.onPreferencesChanged()
        }

        binding.btnClearCache.setOnClickListener {
            (activity as? Listener)?.onClearCacheRequested()
            dismiss()
        }

        renderSavedServers()
    }

    override fun onResume() {
        super.onResume()
        if (_binding != null) {
            refreshNotificationStatusUi()
        }
    }

    private fun refreshNotificationStatusUi() {
        val enabled = store.notificationsEnabled
        val granted = HumanAlertNotifier.hasNotificationPermission(requireContext())
        binding.txtNotificationStatus.text = when {
            !enabled -> getString(R.string.notif_status_disabled)
            !granted -> getString(R.string.notif_status_permission_needed)
            else -> getString(R.string.notif_status_active)
        }
        binding.btnGrantNotifPermission.visibility =
            if (enabled && !granted) View.VISIBLE else View.GONE
        binding.btnCheckAlertsNow.isEnabled = enabled && granted && !store.activeServerUrl.isNullOrBlank()
    }

    private fun runConnectionTest() {
        val rawUrl = binding.edtServerUrl.text?.toString().orEmpty()
        val normalized = UrlHelper.normalizeServerUrl(rawUrl)
        if (normalized == null) {
            binding.tilServerUrl.error = getString(R.string.error_invalid_url)
            return
        }
        binding.tilServerUrl.error = null
        binding.edtServerUrl.setText(normalized)
        showStatus(
            text = getString(R.string.status_testing, normalized),
            isError = false,
            isNeutral = true,
        )
        binding.btnTestConnection.isEnabled = false

        executor.execute {
            val result = ServerConnectionTester.check(normalized)
            activity?.runOnUiThread {
                if (_binding == null || !isAdded) return@runOnUiThread
                binding.btnTestConnection.isEnabled = true
                when (result) {
                    is ConnectionCheckResult.Success -> {
                        lastVerified = result
                        val msg = if (result.demoMode) {
                            getString(R.string.status_connected_demo, result.targetRepo)
                        } else {
                            getString(
                                R.string.status_connected,
                                result.targetRepo,
                                result.activeProfile,
                            )
                        }
                        showStatus(text = msg, isError = false, isNeutral = false)
                    }

                    is ConnectionCheckResult.Failure -> {
                        lastVerified = null
                        showStatus(text = result.message, isError = true, isNeutral = false)
                    }
                }
            }
        }
    }

    private fun showStatus(text: String, isError: Boolean, isNeutral: Boolean) {
        val ctx = requireContext()
        binding.txtTestStatus.visibility = View.VISIBLE
        binding.txtTestStatus.text = text
        when {
            isNeutral -> {
                binding.txtTestStatus.setBackgroundColor(ContextCompat.getColor(ctx, R.color.sf_subtle))
                binding.txtTestStatus.setTextColor(ContextCompat.getColor(ctx, R.color.sf_text_secondary))
            }

            isError -> {
                binding.txtTestStatus.setBackgroundColor(ContextCompat.getColor(ctx, R.color.sf_crimson_bg))
                binding.txtTestStatus.setTextColor(ContextCompat.getColor(ctx, R.color.sf_crimson))
            }

            else -> {
                binding.txtTestStatus.setBackgroundColor(ContextCompat.getColor(ctx, R.color.sf_emerald_bg))
                binding.txtTestStatus.setTextColor(ContextCompat.getColor(ctx, R.color.sf_emerald))
            }
        }
    }

    private fun renderSavedServers() {
        val servers = store.getSavedServers()
        binding.savedServersContainer.removeAllViews()
        if (servers.isEmpty()) {
            binding.savedServersSection.visibility = View.GONE
            return
        }
        binding.savedServersSection.visibility = View.VISIBLE
        val inflater = LayoutInflater.from(requireContext())
        val activeUrl = store.activeServerUrl

        servers.forEach { server ->
            val itemBinding = ItemSavedServerBinding.inflate(
                inflater,
                binding.savedServersContainer,
                false,
            )
            itemBinding.txtSavedLabel.text = server.label
            itemBinding.txtSavedUrl.text = server.url

            val metaParts = buildList {
                if (!server.lastRepo.isNullOrBlank()) add(server.lastRepo)
                if (server.demoMode) add("Demo")
                if (server.url.equals(activeUrl, ignoreCase = true)) add("Active")
            }
            if (metaParts.isNotEmpty()) {
                itemBinding.txtSavedMeta.visibility = View.VISIBLE
                itemBinding.txtSavedMeta.text = metaParts.joinToString(" · ")
            } else {
                itemBinding.txtSavedMeta.visibility = View.GONE
            }

            itemBinding.root.setOnClickListener {
                val updated = store.upsertServer(
                    url = server.url,
                    label = server.label,
                    lastRepo = server.lastRepo,
                    demoMode = server.demoMode,
                )
                (activity as? Listener)?.onServerSelected(updated)
                dismiss()
            }

            itemBinding.btnRemoveSaved.setOnClickListener {
                store.removeServer(server.url)
                renderSavedServers()
            }

            binding.savedServersContainer.addView(itemBinding.root)
        }
    }

    override fun onDestroyView() {
        super.onDestroyView()
        _binding = null
    }

    override fun onDestroy() {
        super.onDestroy()
        executor.shutdownNow()
    }

    companion object {
        const val TAG = "ServerSettingsBottomSheet"
    }
}
