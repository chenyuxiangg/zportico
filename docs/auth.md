# 登录鉴权

单用户网关，没有用户表。设置环境变量 `PORTICO_AUTH_PASSWORD` 即开启登录：

```bash
PORTICO_AUTH_PASSWORD='一个足够长的密码'
```

未设置时保持原行为（仅本机回环可写设置，无登录页）；设置后：

- 浏览器打开任意页面先显示登录页（只有密码输入框）；
- 所有 `/api/` 请求必须带有效会话 Cookie，健康检查与登录接口除外；
- 登录成功后 Cookie 为 HMAC 签名（密钥由密码派生），有效期默认 24 小时；
- 改密码会让所有旧会话立即失效；
- 登录失败按 IP 限速：每分钟最多 10 次；
- 已登录时允许从公网 Host 保存设置/密钥，但仍校验 `Origin` 与 `Host` 同源；
- 设置页「高级」里有「退出登录」。

## 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `PORTICO_AUTH_PASSWORD` | 空（关闭） | 登录密码；空字符串等于关闭鉴权 |
| `PORTICO_AUTH_SESSION_HOURS` | `24` | 会话有效小时数 |
| `PORTICO_AUTH_COOKIE_SECURE` | 空 | 设为 `1` 时 Cookie 加 `Secure`（HTTPS 后面板必须开） |

## Docker Compose

```yaml
services:
  zportico:
    environment:
      TZ: Asia/Shanghai
      PORTICO_AUTH_PASSWORD: ${PORTICO_AUTH_PASSWORD:?set in .env}
```

同目录 `.env`（`chmod 600`）：

```bash
PORTICO_AUTH_PASSWORD=<生成的密码>
```

改密码：编辑 `.env` → `docker compose up -d`（旧 Cookie 自动失效）。

## 安全边界

- 密码走 HTTP 时会明文传输；公网部署建议放在 HTTPS 反代后，或只走 SSH 隧道；
- 这是单密码共享鉴权，不是多用户/权限系统；会话 Cookie 只保存在浏览器；
- 登录页与静态资源本身公开，但未登录拿不到任何 `/api/` 数据；
- 限速状态在进程内存里，重启清零；单 worker 部署有效。
