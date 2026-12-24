/**
 * 对话协议版本：与网关 `src/portico/kernel/protocol.py` 的 `CHAT_PROTOCOL` 对齐。
 *
 * 页面是单页应用，用户可能把标签页挂很多天不刷新：那段时间里跑的是旧构建。
 * 每次 `POST /chat/stream` 都带上这个版本号，网关据此把「旧页面」认出来并回一句
 * 能照做的提示（`client_outdated` → 刷新页面），而不是当成参数错误。
 *
 * 破坏兼容的改动要同步两边并 +1；`tests/kernel/test_client_protocol.py` 会比对
 * 这两个字面量，忘了改就会失败。
 */
export const CHAT_PROTOCOL = 2
