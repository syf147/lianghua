# 网页内数据更新代理（一次性配置）

GitHub Pages 是静态网站，不能把 GitHub Actions 写权限密钥放在网页 JavaScript 中。这个 Worker 在 Cloudflare 上安全保存密钥，并由网页按钮调用；网页不会跳转到 GitHub。

## 1. 创建 Turnstile 验证

1. 登录 Cloudflare，打开 **Turnstile**。
2. 新建 Widget，Widget 类型选择 Managed。
3. 域名填写 `syf147.github.io`。
4. 保存并记下 **Site key** 和 **Secret key**。

## 2. 创建 Worker

1. Cloudflare 控制台进入 **Workers & Pages**，选择创建 Worker。
2. Worker 名称可用 `lianghua-update-proxy`。
3. 将本目录的 `update-proxy.js` 全部内容复制到 Worker 在线编辑器，保存并 Deploy。
4. 记下部署后得到的 Worker URL，例如 `https://lianghua-update-proxy.<你的账号>.workers.dev`。

## 3. 设置 Worker Secrets

在 Worker 的 **Settings → Variables and Secrets** 中新增以下两项，类型均选择 Secret：

- `GITHUB_TOKEN`：GitHub Fine-grained personal access token，只授予仓库 `syf147/lianghua` 的 **Actions: Read and write** 权限。此令牌只保存在 Worker，不要写进网页或提交到仓库。
- `TURNSTILE_SECRET`：第 1 步取得的 Turnstile Secret key。

保存后重新 Deploy Worker。

## 4. 把公开配置写入网页

打开仓库 `index.html`，找到：

```js
const UPDATE_PROXY_URL="";
const TURNSTILE_SITE_KEY="";
```

把它们改成：

- `UPDATE_PROXY_URL`：第 3 步的 Worker URL。
- `TURNSTILE_SITE_KEY`：第 1 步的 Turnstile Site key（Site key 是公开值，可以放网页）。

提交后等 GitHub Pages 部署完成。以后在网站顶部完成安全验证，再点“更新全部数据”。页面会等待 GitHub Actions 抓取、GitHub Pages 发布，然后自动重新读取行情、产业指标和图表。

## 安全说明

- GitHub Token 只保存在 Cloudflare Worker Secret 中，绝不能放入 `index.html`。
- Worker 只接受来自 `https://syf147.github.io` 的浏览器请求，并要求 Turnstile 验证。
- Worker 会阻止已有任务运行时再次启动，并限制手动更新频率。
- 当前网站每日定时更新任务保持不变；这个 Worker 只增加网页内的手动触发能力。
