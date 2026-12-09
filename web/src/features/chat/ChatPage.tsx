import { useCallback, useEffect, useMemo, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { api, defaultAlias, modelAliases } from '../../api/client'
import type { ApprovalDecision, RequestOverrides } from '../../api/types'
import { Button } from '../../components/Button'
import { MenuIcon } from '../../components/icons'
import { draftKey, useUiStore } from '../../lib/uiStore'
import { Composer } from './Composer'
import { EventStream } from './EventStream'
import { MessageList } from './MessageList'
import { messageText } from './MessageBubble'
import { ModelPicker } from './ModelPicker'
import { ReloadButton } from './ReloadButton'
import { SessionSidebar } from './SessionSidebar'
import { SessionOverridePanel } from './SessionOverridePanel'
import {
  describeOverrides,
  draftFromOverrides,
  emptyDraft,
  loadOverride,
  migratePending,
  overrideButtonLabel,
  overridesFromDraft,
  saveOverride,
  validateDraft,
  type OverrideDraft,
} from './sessionOverrides'
import { useChatStream } from './useChatStream'
import { SettingsPage } from '../settings/SettingsPage'

/** 对话页：左侧会话列表，中间消息流，底部输入框，顶栏模型选择器。 */
export function ChatPage() {
  const queryClient = useQueryClient()

  const activeSessionId = useUiStore((state) => state.activeSessionId)
  const setActiveSessionId = useUiStore((state) => state.setActiveSessionId)
  const sidebarOpen = useUiStore((state) => state.sidebarOpen)
  const toggleSidebar = useUiStore((state) => state.toggleSidebar)
  const selectedModel = useUiStore((state) => state.selectedModel)
  const setSelectedModel = useUiStore((state) => state.setSelectedModel)
  const draft = useUiStore((state) => state.drafts[draftKey(activeSessionId)] ?? '')
  const setDraft = useUiStore((state) => state.setDraft)

  const [restError, setRestError] = useState<string | null>(null)
  const [pendingUser, setPendingUser] = useState<string | null>(null)
  const [view, setView] = useState<'chat' | 'events' | 'settings'>('chat')
  const [toolsOn, setToolsOn] = useState(true)
  const [decidingTool, setDecidingTool] = useState(false)
  const [overrideOpen, setOverrideOpen] = useState(false)
  const [overrideDraft, setOverrideDraft] = useState<OverrideDraft>(emptyDraft())
  const [overrideError, setOverrideError] = useState<string | null>(null)
  const [activeOverride, setActiveOverride] = useState<RequestOverrides | null>(null)

  const sessionsQuery = useQuery({
    queryKey: ['sessions'],
    queryFn: () => api.listSessions({ limit: 100 }),
  })
  const modelsQuery = useQuery({
    queryKey: ['models'],
    queryFn: api.models,
    staleTime: 60_000,
  })
  const catalogQuery = useQuery({
    queryKey: ['catalog'],
    queryFn: api.catalog,
    staleTime: 60_000,
  })
  const healthQuery = useQuery({
    queryKey: ['health'],
    queryFn: api.health,
    refetchInterval: 30_000,
    retry: false,
  })
  const messagesQuery = useQuery({
    queryKey: ['messages', activeSessionId],
    queryFn: () => api.listMessages(activeSessionId ?? '', { limit: 200 }),
    enabled: Boolean(activeSessionId),
  })
  // 没装 tool.runtime 插件时这个接口返回 501：不当错误处理，只是没有工具可用。
  const toolsQuery = useQuery({
    queryKey: ['tools'],
    queryFn: api.tools,
    staleTime: 60_000,
    retry: false,
  })
  // 还在等确认的工具调用：刷新页面后历史里的卡片也要能批准，所以单独轮询。
  const approvalsQuery = useQuery({
    queryKey: ['tool-approvals', activeSessionId],
    queryFn: () => api.listToolApprovals(activeSessionId ?? '', 'pending'),
    enabled: Boolean(activeSessionId),
    refetchInterval: 5_000,
    retry: false,
  })
  // 覆盖面板里要列出已有的密钥名；与设置页共用同一个查询键。
  const settingsQuery = useQuery({ queryKey: ['settings'], queryFn: api.settings })
  const secretNames = (settingsQuery.data?.secrets ?? []).map((secret) => secret.name)

  const { state, send, decideTool, stop, reset, isStreaming } = useChatStream({
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ['messages'] })
      void queryClient.invalidateQueries({ queryKey: ['sessions'] })
      void queryClient.invalidateQueries({ queryKey: ['tool-approvals'] })
    },
  })

  const sessions = sessionsQuery.data?.items ?? []
  const messages = messagesQuery.data?.items ?? []
  const tools = toolsQuery.data?.items ?? []
  const activeTools = toolsOn ? tools : []
  const pendingCallIds = useMemo(
    () => new Set((approvalsQuery.data?.items ?? []).map((item) => item.call_id)),
    [approvalsQuery.data],
  )

  // 没有选中模型时，用网关的默认别名兜底
  useEffect(() => {
    if (selectedModel || !modelsQuery.data) return
    const fallback = defaultAlias(modelsQuery.data) ?? modelAliases(modelsQuery.data)[0] ?? null
    if (fallback) setSelectedModel(fallback)
  }, [modelsQuery.data, selectedModel, setSelectedModel])

  // 服务端建了新会话就切过去
  useEffect(() => {
    const sessionId = state.sessionId
    if (sessionId && sessionId !== activeSessionId) setActiveSessionId(sessionId)
  }, [state.sessionId, activeSessionId, setActiveSessionId])

  // 切会话时载入这个会话存着的覆盖
  const storage = typeof window === 'undefined' ? null : window.localStorage
  useEffect(() => {
    const saved = loadOverride(storage, activeSessionId)
    setActiveOverride(saved)
    setOverrideDraft(draftFromOverrides(saved))
    setOverrideError(null)
    // storage 每次渲染都是同一个对象，这里只需要在换会话时重读
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeSessionId])

  // 会话刚建出来：把「还没会话时」暂存的覆盖挪到它名下
  useEffect(() => {
    const sessionId = state.sessionId
    if (!sessionId) return
    const migrated = migratePending(storage, sessionId)
    if (migrated) {
      setActiveOverride(migrated)
      setOverrideDraft(draftFromOverrides(migrated))
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state.sessionId])

  // 历史里已经出现这条用户消息了，就把本地那份撤掉
  useEffect(() => {
    if (!pendingUser) return
    const found = messages.some(
      (message) => message.role === 'user' && messageText(message) === pendingUser,
    )
    if (found) setPendingUser(null)
  }, [messages, pendingUser])

  // 历史里已经有这条助手消息了，撤掉流式块
  useEffect(() => {
    const messageId = state.messageId
    if (!messageId) return
    if (messages.some((message) => message.id === messageId)) {
      setPendingUser(null)
      reset()
    }
  }, [messages, state.messageId, reset])

  const handleSelect = useCallback(
    (id: string) => {
      setActiveSessionId(id)
      setPendingUser(null)
      setRestError(null)
      reset()
    },
    [setActiveSessionId, reset],
  )

  const handleCreate = useCallback(async () => {
    setRestError(null)
    try {
      const session = await api.createSession(
        selectedModel ? { model: selectedModel } : {},
      )
      setActiveSessionId(session.id)
      setPendingUser(null)
      reset()
    } catch (err) {
      setRestError(err instanceof Error ? err.message : '新建会话失败')
    }
  }, [selectedModel, setActiveSessionId, reset])

  const handleDelete = useCallback(
    async (id: string) => {
      setRestError(null)
      try {
        await api.deleteSession(id)
        if (id === activeSessionId) {
          setActiveSessionId(null)
          setPendingUser(null)
          reset()
        }
        await queryClient.invalidateQueries({ queryKey: ['sessions'] })
      } catch (err) {
        setRestError(err instanceof Error ? err.message : '删除会话失败')
      }
    },
    [activeSessionId, setActiveSessionId, queryClient, reset],
  )

  const handleSend = useCallback(async () => {
    const text = draft.trim()
    if (!text || isStreaming) return
    setDraft(activeSessionId, '')
    setPendingUser(text)
    await send({
      text,
      sessionId: activeSessionId,
      model: selectedModel,
      tools: activeTools,
      overrides: activeOverride,
    })
  }, [
    draft,
    isStreaming,
    activeSessionId,
    selectedModel,
    activeTools,
    activeOverride,
    setDraft,
    send,
  ])

  const handleRetry = useCallback(() => {
    const text = draft.trim() || messages.slice(-1)[0]?.content?.[0]?.text || ''
    if (!text || isStreaming) return
    setPendingUser(text)
    void send({
      text,
      sessionId: activeSessionId,
      model: selectedModel,
      tools: activeTools,
      overrides: activeOverride,
    })
  }, [draft, messages, isStreaming, activeSessionId, selectedModel, activeTools, activeOverride, send])

  const handleDecideTool = useCallback(
    async (callId: string, decision: ApprovalDecision) => {
      if (decidingTool || isStreaming) return
      setDecidingTool(true)
      setRestError(null)
      try {
        await decideTool(callId, decision, {
          sessionId: activeSessionId ?? state.sessionId,
          model: selectedModel,
          tools: activeTools,
          overrides: activeOverride,
        })
        await queryClient.invalidateQueries({ queryKey: ['tool-approvals'] })
      } catch (err) {
        setRestError(err instanceof Error ? err.message : '提交审批失败')
      } finally {
        setDecidingTool(false)
      }
    },
    [
      decidingTool,
      isStreaming,
      decideTool,
      activeSessionId,
      state.sessionId,
      selectedModel,
      activeTools,
      activeOverride,
      queryClient,
    ],
  )

  const handleApplyOverride = useCallback(() => {
    const problem = validateDraft(overrideDraft)
    if (problem) {
      setOverrideError(problem)
      return
    }
    const overrides = overridesFromDraft(overrideDraft)
    setOverrideError(null)
    setActiveOverride(overrides)
    saveOverride(storage, activeSessionId, overrides)
  }, [overrideDraft, activeSessionId, storage])

  const handleClearOverride = useCallback(() => {
    setOverrideError(null)
    setActiveOverride(null)
    setOverrideDraft(emptyDraft())
    saveOverride(storage, activeSessionId, null)
  }, [activeSessionId, storage])

  const healthText = healthQuery.isError
    ? '网关未就绪'
    : healthQuery.data?.status === 'ok'
      ? '网关正常'
      : '网关状态未知'

  return (
    <div className="flex h-full">
      {sidebarOpen ? (
        <SessionSidebar
          sessions={sessions}
          activeId={activeSessionId}
          loading={sessionsQuery.isLoading}
          onSelect={handleSelect}
          onCreate={handleCreate}
          onDelete={handleDelete}
        />
      ) : null}

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="flex items-center gap-3 whitespace-nowrap border-b border-slate-200 bg-white px-4 py-2.5">
          <Button
            variant="ghost"
            onClick={toggleSidebar}
            aria-label={sidebarOpen ? '收起会话列表' : '展开会话列表'}
            aria-expanded={sidebarOpen}
          >
            <MenuIcon />
          </Button>
          <ModelPicker
            models={modelsQuery.data}
            catalog={catalogQuery.data}
            value={selectedModel}
            onChange={setSelectedModel}
          />
          <ReloadButton />
          <div className="ml-auto flex items-center gap-2">
            {tools.length > 0 ? (
              <Button
                variant={toolsOn ? 'secondary' : 'ghost'}
                onClick={() => setToolsOn((on) => !on)}
                aria-pressed={toolsOn}
                title={tools.map((tool) => tool.name).join('、')}
              >
                工具（{tools.length}）
              </Button>
            ) : null}
            <Button
              variant={overrideOpen || activeOverride ? 'secondary' : 'ghost'}
              onClick={() => setOverrideOpen((open) => !open)}
              aria-pressed={overrideOpen}
              title={`覆盖：${describeOverrides(activeOverride)}`}
            >
              覆盖（{overrideButtonLabel(activeOverride)}）
            </Button>
            <Button
              variant={view === 'chat' ? 'secondary' : 'ghost'}
              onClick={() => setView('chat')}
              aria-pressed={view === 'chat'}
            >
              对话
            </Button>
            <Button
              variant={view === 'events' ? 'secondary' : 'ghost'}
              onClick={() => setView('events')}
              aria-pressed={view === 'events'}
            >
              事件流
            </Button>
            <Button
              variant={view === 'settings' ? 'secondary' : 'ghost'}
              onClick={() => setView('settings')}
              aria-pressed={view === 'settings'}
            >
              设置
            </Button>
            <span className="text-xs text-slate-400">{healthText}</span>
          </div>
        </header>

        {restError ? (
          <div
            role="alert"
            className="border-b border-red-200 bg-red-50 px-4 py-2 text-sm text-red-700"
          >
            {restError}
          </div>
        ) : null}

        {overrideOpen && view !== 'settings' ? (
          <SessionOverridePanel
            draft={overrideDraft}
            onChange={setOverrideDraft}
            onApply={handleApplyOverride}
            onClear={handleClearOverride}
            onClose={() => setOverrideOpen(false)}
            error={overrideError}
            catalog={catalogQuery.data}
            secretNames={secretNames}
            active={activeOverride !== null}
          />
        ) : null}

        {view === 'chat' ? (
          <MessageList
            messages={messages}
            pendingUser={pendingUser}
            stream={state}
            onRetry={handleRetry}
            onDecideTool={handleDecideTool}
            decidingTool={decidingTool}
            pendingCallIds={pendingCallIds}
          />
        ) : view === 'events' ? (
          <EventStream sessionId={activeSessionId} />
        ) : (
          <SettingsPage onClose={() => setView('chat')} />
        )}

        {view === 'settings' ? null : (
          <Composer
            value={draft}
            onChange={(value) => setDraft(activeSessionId, value)}
            onSend={handleSend}
            onStop={stop}
            streaming={isStreaming}
          />
        )}
      </div>
    </div>
  )
}
