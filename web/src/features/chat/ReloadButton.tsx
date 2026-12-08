import { useCallback, useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'

import { api } from '../../api/client'
import { Button } from '../../components/Button'
import { RefreshIcon } from '../../components/icons'

/** 读密钥的插件：改了密钥文件要重载它们才会生效。 */
const SECRET_PLUGIN_IDS = ['llm.litellm']

type Status =
  | { kind: 'idle' }
  | { kind: 'busy' }
  | { kind: 'ok'; text: string }
  | { kind: 'error'; text: string }

/**
 * 重载按钮：改完 secrets.yaml 或 models.yaml 后点一下就生效，不用重启网关。
 *
 * 流程是「重读模型注册表 → 重载读密钥的插件 → 刷新界面上的模型列表」，
 * 成功后给一句反馈，失败把网关返回的错误显示出来。
 */
export function ReloadButton() {
  const queryClient = useQueryClient()
  const [status, setStatus] = useState<Status>({ kind: 'idle' })
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null)

  useEffect(() => {
    return () => {
      if (timer.current) clearTimeout(timer.current)
    }
  }, [])

  const handleClick = useCallback(async () => {
    setStatus({ kind: 'busy' })
    if (timer.current) {
      clearTimeout(timer.current)
      timer.current = null
    }
    try {
      await api.reloadModels()
      for (const id of SECRET_PLUGIN_IDS) {
        await api.reloadPlugin(id)
      }
      await api.reloadCatalog()
      await queryClient.invalidateQueries({ queryKey: ['models'] })
      await queryClient.invalidateQueries({ queryKey: ['catalog'] })
      await queryClient.invalidateQueries({ queryKey: ['health'] })
      setStatus({ kind: 'ok', text: '已重载' })
      // 成功提示会自动消失，错误提示要留着，等用户看完或下次点击
      timer.current = setTimeout(() => setStatus({ kind: 'idle' }), 3000)
    } catch (err) {
      const message = err instanceof Error ? err.message : '重载失败'
      setStatus({ kind: 'error', text: message })
    }
  }, [queryClient])

  return (
    <div className="flex items-center gap-2">
      <Button
        variant="ghost"
        onClick={handleClick}
        disabled={status.kind === 'busy'}
        title="重读密钥与模型配置：改完 secrets.yaml 或 models.yaml 后点这个，不必重启网关"
      >
        <RefreshIcon />
        {status.kind === 'busy' ? '重载中' : '重载'}
      </Button>
      {status.kind === 'ok' ? (
        <span className="text-xs text-emerald-600">{status.text}</span>
      ) : null}
      {status.kind === 'error' ? (
        <span
          className="max-w-[22rem] truncate text-xs text-red-600"
          title={status.text}
          role="alert"
        >
          {status.text}
        </span>
      ) : null}
    </div>
  )
}
