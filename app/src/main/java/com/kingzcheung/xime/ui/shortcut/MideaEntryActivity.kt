package com.kingzcheung.xime.ui.shortcut

import android.app.Activity
import android.content.Intent
import android.os.Bundle
import com.kingzcheung.xime.ui.feedback.FeedbackActivity

/**
 * 应用列表“a空调”入口：转交给 FeedbackActivity，并带上 feature_midea 模块名。
 * FeedbackActivity 是 exported=false，别名无法直接给它带 extra，所以用这个无界面中转页。
 */
class MideaEntryActivity : Activity() {

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        startActivity(Intent(this, FeedbackActivity::class.java).apply {
            action = Intent.ACTION_VIEW
            putExtra(FeedbackActivity.EXTRA_MODULE, "feature_midea")
        })
        finish()
    }
}
