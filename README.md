# Image2 Workflow SubRouter

这是一个本地浏览器工作流，专门把 `SubRouter + gpt-image-2` 封成一个更顺手的 Image2 面板。

它的目标不是复刻整套 ComfyUI，而是把最常用、最稳定的能力单独拉出来：

- 文生图
- 图生图 / 编辑
- 异步任务轮询
- 本地保存
- 1K / 2K / 4K 比例面板

## 当前结论

- 上游参考版本：`v4.5E`
- 上游 release 发布时间：`2026-05-26`
- 本地复核时间：`2026-05-27`
- 当前这把 SubRouter key 在 `/v1/models` 返回的图片模型是 `gpt-image-2`
- 4K 主要靠 `size` 控制，不需要强依赖单独的 `gpt-image-2-4k` 模型名

## 快速启动

1. 复制一份环境配置：

```powershell
Copy-Item .env.example .env.local
```

2. 把你自己的配置写进 `.env.local`：

```env
SUBROUTER_BASE_URL=https://subrouter.ai
SUBROUTER_API_KEY=sk-your-own-key
SUBROUTER_IMAGE_MODEL=gpt-image-2
IMAGE2_WORKFLOW_PORT=8097
IMAGE2_OUTPUT_DIR=output/image2-workflow
```

3. 启动：

```powershell
cd D:\AIONUI\image2-workflow
python server.py
```

4. 打开：

```text
http://127.0.0.1:8097
```

## 默认行为

- 页面不会把 `API Key` 写进浏览器缓存
- 如果本机 `.env.local` 里已经配置了 `SUBROUTER_API_KEY`，页面里可以留空直接用
- 你也可以临时在页面里粘贴另一个 key 覆盖本机默认值

## 当前验证状态

### 文生图

- 走 `POST /v1/images/generations?async=true`
- 推荐模型：`gpt-image-2`
- 推荐 9:16 4K：`2160x3840`

示例参数：

```json
{
  "model": "gpt-image-2",
  "prompt": "...",
  "size": "2160x3840",
  "quality": "high",
  "output_format": "png",
  "response_format": "url",
  "n": 1
}
```

### 图生图 / 编辑

- 走 `POST /v1/images/edits`
- 参考图过大时会先本地压缩再上传
- 如果页面选了 `url`，后端也会优先改成更稳的 `b64_json`

这样做是为了尽量减少中转站在 `edits` 链路上的断连和超时。

## 1K / 2K / 4K 支持情况

`D:\AIONUI\output\image2-workflow-tests\matrix-high-quality-report.json`

这份报告记录了 `2026-05-22` 的 27 组高质量矩阵测试，结果是：

- 比例：`1:1` `3:2` `2:3` `4:3` `3:4` `16:9` `9:16` `21:9` `9:21`
- 分辨率：`1K` `2K` `4K`
- 结果：`27 / 27` 成功

## 学习笔记

上游 `v4.5E` 的 Image2 工作流拆解见：

- `docs/v4.5E-study.md`

里面记录了：

- 哪些上游工作流最关键
- 为什么 4K 的重点在 `size`
- 为什么图生图需要更保守的上传和返回策略

## 当前限制

- `generations` 链路整体比较稳
- `edits` 链路仍可能遇到中转站侧问题，比如 `524` 或服务端提前断开连接
- 如果图生图失败，而文生图正常，优先怀疑中转站编辑链路稳定性，而不是本地尺寸面板

## 开源安全

- 不要把 `.env.local` 提交到 GitHub
- 仓库已经忽略 `.env.local`
- 公开仓库时只保留 `.env.example`
