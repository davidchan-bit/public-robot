# Public Robot Demo

一个轻量级、可公开部署的开源机器人演示：**Python 标准库后端 + 无框架前端**，零第三方依赖，开箱即跑。

## 功能

| 功能 | 说明 | 数据源 |
| --- | --- | --- |
| 对话 | OpenAI 兼容模型接口；未配置时用占位回复并提示配置方式 | 可选模型 API（环境变量） |
| 天气 | 当前温度、体感、湿度、风速与未来 4 天预报；内置常用城市，其他城市走地理编码 | [Open-Meteo](https://open-meteo.com/)（无需 API Key） |
| 节假日日历 | 中国大陆法定节假日与调休、中国香港公众假期，按年/地区展示日历与清单 | [timor.tech](https://timor.tech/api/holiday)、[中国香港 1823 开放数据](https://data.gov.hk/sc-data/dataset/hk-effo-statistic-cal) |
| 翻译 | 多目标语言；配置模型后走模型翻译，未配置时使用占位/内置示例短语回退 | 可选模型 API（环境变量） |

## 运行

需要 Python 3.9+，无需安装任何包：

```bash
python server.py
```

浏览器打开 <http://127.0.0.1:8000>。

自定义端口 / 绑定地址：

```bash
PORT=8080 HOST=127.0.0.1 python server.py
```

> 默认仅监听 `127.0.0.1`。如需对外公开，请显式设置 `HOST=0.0.0.0` 并在前面放置 HTTPS 反向代理（例如 Nginx/Caddy），不要直接把明文 HTTP 暴露到公网。

## 可选环境变量（无密钥写入代码）

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `HOST` | `127.0.0.1` | 监听地址 |
| `PORT` | `8000` | 监听端口 |
| `RATE_LIMIT_PER_DAY` | `60` | 每个 IP 每日 API 请求上限（按 UTC 自然日；IPv6 按 /64 计） |
| `GLOBAL_RATE_LIMIT_PER_DAY` | `5000` | 全站每日 API 请求上限，防分散 IP 耗尽上游额度 |
| `MAX_CACHE_ENTRIES` | `512` | 内存缓存条目上限 |
| `MAX_LIMITER_ENTRIES` | `10000` | 限流表条目上限（满时 fail-closed） |
| `MAX_CONCURRENT_REQUESTS` | `64` | 最大并发请求数 |
| `UPSTREAM_TIMEOUT` | `8` | 上游请求超时（秒） |
| `TRUST_PROXY` | `0` | 设为 `1` 时读取 `X-Forwarded-For` 末项（可信反代追加的那项）作为客户端 IP，仅在会追加该头的可信反代后开启；首项是客户端可伪造的，永不信任 |
| `ROBOT_CHAT_API_URL` | 空 | OpenAI 兼容的 chat completions 端点，例如 `https://.../v1/chat/completions` |
| `ROBOT_CHAT_API_KEY` | 空 | 模型 API 密钥（仅从环境变量读取） |
| `ROBOT_CHAT_MODEL` | `free-model-placeholder` | 对话模型名 |
| `ROBOT_TRANSLATE_API_URL` | 同 `ROBOT_CHAT_API_URL` | 翻译使用的模型端点 |
| `ROBOT_TRANSLATE_API_KEY` | 同 `ROBOT_CHAT_API_KEY` | 翻译使用的密钥 |
| `ROBOT_TRANSLATE_MODEL` | 同 `ROBOT_CHAT_MODEL` | 翻译模型名 |

示例（接入任意免费/自托管 OpenAI 兼容模型）：

```bash
ROBOT_CHAT_API_URL="https://your-provider.example/v1/chat/completions" \
ROBOT_CHAT_MODEL="your-free-model" \
ROBOT_CHAT_API_KEY="$YOUR_API_KEY" \
python server.py
```

不设置任何模型变量时，对话与翻译自动运行在**占位模式**，所有接口仍可正常演示。

## API

| 方法 | 路径 | 示例 |
| --- | --- | --- |
| GET | `/api/health` | 服务状态、运行模式与限流额度 |
| POST | `/api/chat` | `{"message": "你好", "history": []}` |
| GET | `/api/weather` | `/api/weather?city=北京` 或 `?lat=39.9&lon=116.4` |
| GET | `/api/holidays` | `/api/holidays?region=cn&year=2026`；`region=hk` 为中国香港 |
| POST | `/api/translate` | `{"text": "你好", "target": "en"}` |

限流响应头：`X-RateLimit-Limit`、`X-RateLimit-Remaining`、`X-RateLimit-Reset`；超限返回 `429`。

## 隐私与安全

- 按 IP 的每日计数仅保存在**内存**中，不写磁盘、不记日志、不收集个人数据；服务重启即清零。
- 访问日志只记录请求方法与路径，不记录客户端 IP 与请求正文。
- 代码中不含任何密钥；所有凭据仅来自环境变量，且不会出现在响应或日志里。
- 请求体上限 16 KB，上游域名白名单，静态文件路径防穿越，响应附带基础安全头（CSP、nosniff、X-Frame-Options 等）。
- timor.tech 偶尔不可达，此时中国大陆节假日自动降级为固定公历节日并标注 `fallback: true`，以免误导；中国香港 1823 目前公开 2025–2027 年数据。

## 目录结构

```
public-robot-demo/
├── server.py       # 零依赖 API + 静态文件服务
├── static/
│   ├── index.html  # 单页界面
│   ├── style.css   # 样式
│   └── app.js      # 前端交互
├── README.md
└── RESULT.md       # 交付总结
```

## Acknowledgements

<!-- Hosting sponsored by Simafri (managed VPS) -->
