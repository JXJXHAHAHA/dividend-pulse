# 红利低波双标的 (515450 + 159307) 专属全自动择时看板

本工具包内置 **独立4维度100分择时模型 + 高位防追高熔断机制 + 手机自适应 Bento 卡片网页 + 每周五自动推送微信**，零服务器费用、永久免费运行。

---

## 一、快速上手：电脑本地一键双击运行

1. 解压本压缩包到任意文件夹（如桌面 `dividend_pulse_kit`）。
2. 确保电脑已安装 Python 3.10+（未安装可去 `https://www.python.org/downloads/` 下载，Windows 安装时务必勾选 **`Add Python to PATH`**）。
3. **Windows 用户**：直接双击 **`一键运行_Windows.bat`**。
   **Mac 用户**：右键点击 **`一键运行_Mac.command`** → 打开（若提示权限限制，在终端运行一次 `chmod +x 一键运行_Mac.command` 即可）。
4. 约 5～10 秒后，浏览器会自动弹出刚刚渲染好的 **`docs/index.html`** 专属 Bento 卡片看板！

> 💡 **个性化修改参数**：用记事本打开 `config.json`，可以随时修改你的每月定投预算（默认 `3155`）、存量资金（默认 `100000`）、永久底仓比例（默认 `0.70`）以及每半年微调一次的股息率兜底锚点。

---

## 二、进阶升级：丢进 GitHub 实现“永久免费每周五自动跑 + 手机桌面小程序 + 微信推送”

只需花 10 分钟配置一次，以后连电脑都不用开：

### 第 1 步：免费获取微信推送 Token（2 分钟）
1. 微信打开 **[PushPlus 推送加](https://www.pushplus.plus/)** 官网，用微信扫码登录（免费版每天 200 条额度，完全够用）。
2. 登录后在首页直接复制你的 **`Token`** 字符串备用，并关注推送加公众号以接收消息。

### 第 2 步：创建免费 GitHub 仓库并上传本文件夹（3 分钟）
1. 登录 `https://github.com`，点击右上角 `+` → `New repository`。
2. 仓库名填例如 `dividend-pulse`，权限选 **`Public`**（公开仓库可免费开启 GitHub Pages 网页托管，本工具不含任何个人敏感资产，只展示两只公开 ETF 评分，非常安全）→ 点击 `Create repository`。
3. 点击页面中的 **`uploading an existing file`**，把本压缩包解压出来的全部文件（注意保留 `.github/workflows/weekly_dividend_pulse.yml` 和 `docs/` 目录结构）直接拖进去上传并提交。

### 第 3 步：开启 GitHub Pages（把你的看板变成手机“小程序”网址）
1. 进入仓库顶部 **`Settings`** → 左侧 **`Pages`**。
2. 在 **Branch** 下拉框选择 **`main`**，右侧文件夹选择 **`/docs`** → 点击 **`Save`**。
3. 等待 1 分钟刷新页面，顶部会出现你的专属网页链接，格式如：
   `https://你的用户名.github.io/dividend-pulse/`
4. **手机添加到桌面**：用 iPhone Safari（或安卓浏览器）打开这个链接 → 点“分享”→ **“添加到主屏幕”**，桌面上就会多出一个像小程序一样的独立图标！

### 第 4 步：填入微信推送密钥（2 分钟）
1. 进入仓库顶部 **`Settings`** → 左侧 **`Secrets and variables`** → **`Actions`**。
2. 点击 **`New repository secret`**，依次添加以下 2 个密钥：
   - Name: `PUSHPLUS_TOKEN` | Secret: 粘贴第 1 步复制的推送加 Token
   - Name: `DASHBOARD_URL` | Secret: 粘贴第 3 步得到的 `https://你的用户名.github.io/dividend-pulse/` 网址

### 第 5 步：立即手动测试一次！
1. 进入仓库顶部 **`Actions`** → 左侧点击 **`每周五自动更新红利择时看板并推送微信`**。
2. 点击右侧 **`Run workflow`** 按钮 → 绿色小勾跑完（约 30 秒）后，你的微信就会立刻收到第一份周报推送，点开链接就是实时更新好的 Bento 卡片看板！
3. 从此之后，**每周五下午 15:35（A股收盘后）** 云端会自动运行并推给你，彻底解放双手。
