package com.kingzcheung.xime.ui.settings
import com.kingzcheung.xime.settings.*

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Slider
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.kingzcheung.xime.settings.SettingsPreferences

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun HandwritingSettingsContent(onBack: () -> Unit) {
    val context = LocalContext.current
    var strokeWaitMs by remember {
        mutableIntStateOf(SettingsPreferences.getHandwritingStrokeWaitMs(context))
    }
    var filterSymbols by remember {
        mutableStateOf(SettingsPreferences.isHandwritingFilterSymbolsEnabled(context))
    }

    Scaffold(
        containerColor = MaterialTheme.colorScheme.surface,
        topBar = {
            TopAppBar(
                title = { Text("手写") },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(
                            imageVector = Icons.AutoMirrored.Filled.ArrowBack,
                            contentDescription = "返回"
                        )
                    }
                },
                colors = TopAppBarDefaults.topAppBarColors(
                    containerColor = MaterialTheme.colorScheme.surface,
                    titleContentColor = MaterialTheme.colorScheme.onSurface
                )
            )
        }
    ) { paddingValues ->
        LazyColumn(
            modifier = Modifier
                .fillMaxSize()
                .padding(paddingValues)
                .padding(horizontal = 16.dp),
            verticalArrangement = Arrangement.spacedBy(16.dp)
        ) {
            item {
                SettingsSection(title = "识别", content = {
                    Column(modifier = Modifier.padding(16.dp)) {
                        Text(
                            text = "笔画等待时间",
                            style = MaterialTheme.typography.bodyLarge,
                            fontWeight = FontWeight.Medium
                        )
                        Text(
                            text = "停笔超过该时间即视为当前字写完：首选字自动上屏为等待态，" +
                                "可点候选栏换字；开始写下一笔后定稿。",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                            modifier = Modifier.padding(top = 4.dp, bottom = 12.dp)
                        )
                        Text(
                            text = "$strokeWaitMs ms",
                            style = MaterialTheme.typography.titleMedium,
                            color = MaterialTheme.colorScheme.primary
                        )
                        Slider(
                            value = strokeWaitMs.toFloat(),
                            onValueChange = { strokeWaitMs = it.toInt() },
                            onValueChangeFinished = {
                                SettingsPreferences.setHandwritingStrokeWaitMs(context, strokeWaitMs)
                            },
                            valueRange = SettingsPreferences.HANDWRITING_STROKE_WAIT_MS_MIN.toFloat()..
                                SettingsPreferences.HANDWRITING_STROKE_WAIT_MS_MAX.toFloat(),
                            steps = 36
                        )
                        Text(
                            text = "范围 150–2000 ms，默认 500 ms（越短上屏越快，越长越适合慢写）",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                })
            }
            item {
                SettingsSection(title = "候选", content = {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(16.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Column(modifier = Modifier.weight(1f)) {
                            Text(
                                text = "过滤特殊符号与偏旁部首",
                                style = MaterialTheme.typography.bodyLarge,
                                fontWeight = FontWeight.Medium
                            )
                            Text(
                                text = "默认开启：手写候选只保留汉字，去掉符号、字母、数字及康熙部首等纯部首字形；" +
                                    "「一」这类常用汉字仍然保留。",
                                style = MaterialTheme.typography.bodySmall,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                                modifier = Modifier.padding(top = 4.dp)
                            )
                        }
                        Switch(
                            checked = filterSymbols,
                            onCheckedChange = {
                                filterSymbols = it
                                SettingsPreferences.setHandwritingFilterSymbolsEnabled(context, it)
                            }
                        )
                    }
                })
            }
        }
    }
}
