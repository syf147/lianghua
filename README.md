# LH 生猪期货短线研究终端

纯静态 GitHub Pages 网站，无需在访问者电脑安装 Python。

## 发布
1. 在仓库 Settings → Pages → Build and deployment 中选择 **GitHub Actions**。
2. 保存后，进入 Actions 查看工作流运行状态。
3. 首次发布成功后访问 https://syf147.github.io/lianghua/ 。

## 数据说明
网页从 `data/latest.json` 读取日线数据。当前文件是“等待更新”状态，不包含虚构行情。行情自动更新任务尚未接入，需配置并验证数据源后才能显示真实行情。

## 功能
- 日线收盘、成交量、持仓量展示
- MA5/10/20、RSI、MACD 计算
- 简单多空观察分（不是上涨概率）

不提供实时行情或交易下单。主力连续合约换月时需注意连续价格与具体可交易合约的差异。
