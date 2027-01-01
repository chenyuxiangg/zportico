import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'

import { api } from '../../api/client'
import type {
  ApprovalDecision,
  Attachment,
  ChatRequestContent,
  GraphSnapshot,
  Message,
  Project,
  Session,
} from '../../api/types'
import { draftKey, useUiStore } from '../../lib/uiStore'
import { useMediaQuery, MOBILE_QUERY } from '../../lib/useMediaQuery'
import {
  PANEL_DEFAULT,
  PANEL_MIN,
  SIDEBAR_DEFAULT,
  SIDEBAR_MIN,
  clampPanelWidth,
  clampSidebarWidth,
  maxPanelWidth,
  maxSidebarWidth,
} from '../../lib/layout'
import { useViewportWidth } from '../../lib/useViewportWidth'
import { useVisualViewportHeight } from '../../lib/useVisualViewportHeight'
import {
  attachmentPart,
  checkFile,
  DEFAULT_MAX_BYTES,
  makePending,
  type PendingAttachment,
} from './attachments'
import { AutoResumeCard } from './AutoResumeCard'
import { groupArchives, invalidateSessionLists } from './archiveGroups'
import { Composer } from './Composer'
import { goalCreateNotice, goalResumeNotice } from './goalRound'
import { TaskTreePanel } from './TaskTreePanel'
import { GraphPanel } from './GraphPanel'
import { TrajectoryView } from './TrajectoryView'
import { MessageList } from './MessageList'
import { mergeEarlierMessages } from './messagePaging'
import { MobilePendingDock } from './MobilePendingDock'
import { ModelMenu } from './ModelMenu'
import { EffortMenu } from './EffortMenu'
import {
  effortInfoFor,
  effortOptions as effortOptionsFor,
  normalizeEffort,
} from './modelEfforts'
import { messageText } from './MessageBubble'
import { NoticeBar } from './NoticeBar'
import { PendingCenter } from './PendingCenter'
import { useTransientNotice } from './useTransientNotice'
import { RightPanel } from './RightPanel'
import { ResizeHandle } from './ResizeHandle'
import { ProjectAgentsDialog } from './ProjectAgentsDialog'
import { ProjectEnvDialog } from './ProjectEnvDialog'
import { ProjectSandboxDialog } from './ProjectSandboxDialog'
import { ProjectTokensDialog } from './ProjectTokensDialog'
import { ProjectDialog } from './ProjectDialog'
import { SessionAuthzDialog } from './SessionAuthzDialog'
import { SessionSidebar } from './SessionSidebar'
import { SessionStatusStrip } from './SessionStatusStrip'
import { TopBar, type MainView } from './TopBar'
import { TurnNav } from './TurnNav'
import { TurnRail } from './TurnRail'
import { UndoToast } from './UndoToast'
import { buildTurnIndex, type TurnEntry } from './turnIndex'
import { readScrollAnchor, useScrollAnchorStore } from './scrollAnchorStore'
import type { TurnJumpRequest } from './useTurnNav'
import { UsageView } from './UsageView'
import { streamRetention } from './bubbleLedger'
import { deriveSessionStatus } from './sessionStatus'
import { useChatStream } from './useChatStream'
import { usePendingCenter, useSessionPulse } from './useSessionPulse'
import { PENDING_KEY, streamKey } from './streamStore'
import { useSessionSync } from './useSessionSync'
import { SettingsPage } from '../settings/SettingsPage'
import { GraphModelsDialog } from '../graph/GraphModelsDialog'

/**
 * ADE 主界面（v2）：左会话 / 中对话·轨迹·用量 / 右文件·Worktree。
 * 设置是独立整页（顶栏齿轮或侧栏页脚进入）。
 */
/** 一页消息条数：默认取最新一页，更早的用「加载更早」向前翻。 */
const MESSAGE_PAGE_SIZE = 80

export function ChatPage() {
  const queryClient = useQueryClient()

  // iOS 键盘弹起时 100dvh 不变：把真实可视高度写到 --ade-app-height，壳子别被键盘压住
  useVisualViewportHeight()

  const activeSessionId = useUiStore((state) => state.activeSessionId)
  const setActiveSessionId = useUiStore((state) => state.setActiveSessionId)
  const setSidebarOpen = useUiStore((state) => state.setSidebarOpen)
  const sidebarOpen = useUiStore((state) => state.sidebarOpen)
  const toggleSidebar = useUiStore((state) => state.toggleSidebar)
  /** 桌面端右栏（文件/Worktree）的展开状态；手机端走抽屉，不受它影响。 */
  const panelOpen = useUiStore((state) => state.panelOpen)
  const togglePanel = useUiStore((state) => state.togglePanel)
  const setPanelOpen = useUiStore((state) => state.setPanelOpen)
  const storedSidebarWidth = useUiStore((state) => state.sidebarWidth)
  const storedPanelWidth = useUiStore((state) => state.panelWidth)
  const setSidebarWidth = useUiStore((state) => state.setSidebarWidth)
  const setPanelWidth = useUiStore((state) => state.setPanelWidth)
  const viewportWidth = useViewportWidth()
  const selectedModel = useUiStore((state) => state.selectedModel)
  const setSelectedModel = useUiStore((state) => state.setSelectedModel)
  const reasoningEffort = useUiStore((state) => state.reasoningEffort)
  const setReasoningEffort = useUiStore((state) => state.setReasoningEffort)
  const draft = useUiStore((state) => state.drafts[draftKey(activeSessionId)] ?? '')
  const setDraft = useUiStore((state) => state.setDraft)

  const [restError, setRestError] = useState<string | null>(null)
  // 一次性提示（同步结果、续行开关、停止请求…）：渐显→保持→渐隐→自动消失。
  // 生命周期在 NoticeBar 里推进，这里只持有「当前是哪一条 + 自增 id」。
  const [notice, setNotice] = useTransientNotice()
  // 从后台回来时强制重订阅同步流：先接最近一段，其余后台补齐。
  const [syncResync, setSyncResync] = useState<{
    key: number
    range: { sessionId: string; from: number; latest: number } | null
  }>({ key: 0, range: null })
  const localStreamingRef = useRef(false)
  // 生成期间用户发的消息进服务端收件箱（落库、刷新不丢），由网关自己派出。
  // 按会话记：A 正在生成时切到 B，B 里不能冒出 A 刚发的那句话。
  const [pendingUsers, setPendingUsers] = useState<Record<string, string>>({})
  // 待发送的附件：选好先本地预览，发送时才真正上传（对齐 DSH 的 attachment）。
  const [attachments, setAttachments] = useState<PendingAttachment[]>([])
  const [uploading, setUploading] = useState(0)
  const attachmentSeq = useRef(0)
  const [view, setView] = useState<MainView>(() => {
    // ?view=events|usage 深链（验收/分享用）
    const requested = typeof window === 'undefined'
      ? null
      : new URLSearchParams(window.location.search).get('view')
    return requested === 'events' || requested === 'usage' ? requested : 'chat'
  })
  const [projectDialogOpen, setProjectDialogOpen] = useState(false)
  const [agentsProject, setAgentsProject] = useState<Project | null>(null)
  const [sandboxProject, setSandboxProject] = useState<Project | null>(null)
  const [envProject, setEnvProject] = useState<Project | null>(null)
  const [authzOpen, setAuthzOpen] = useState(false)
  const [tokensProject, setTokensProject] = useState<Project | null>(null)
  const [settingsOpen, setSettingsOpen] = useState(() =>
    typeof window !== 'undefined' &&
    new URLSearchParams(window.location.search).get('settings') === '1',
  )
  const [decidingTool, setDecidingTool] = useState(false)
  const isMobile = useMediaQuery(MOBILE_QUERY)
  /** 平板/窄桌面：右栏会挤压正文，先自动收起，用户仍可手动展开。 */
  const isNarrow = useMediaQuery('(max-width: 1023px)')
  /** 手机端右栏抽屉的开关（桌面端右栏用 uiStore 的 panelOpen）。 */
  const [panelDrawerOpen, setPanelDrawerOpen] = useState(false)
  const [graphModelId, setGraphModelId] = useState('')
  const [graphModelsOpen, setGraphModelsOpen] = useState(false)
  /** 会话搜索：q 直接交给服务端（标题 + 消息内容都能搜）。 */
  const [sessionSearch, setSessionSearch] = useState('')
  /** 正在延迟删除的会话：6 秒内可撤销。 */
  const [pendingDelete, setPendingDelete] = useState<{ id: string; title: string } | null>(null)
  const pendingDeleteRef = useRef<{ id: string; title: string } | null>(null)
  const deleteTimerRef = useRef<number | null>(null)
  /** 编辑并重发：记录要替换的那一轮。 */
  const [editingTurn, setEditingTurn] = useState<{ sessionId: string; turnId: string } | null>(null)

  // 手机上会话列表是抽屉：进入窄屏时先收起（桌面偏好可能把它持久化成 true）
  useEffect(() => {
    if (isMobile) setSidebarOpen(false)
    else setPanelDrawerOpen(false)
  }, [isMobile, setSidebarOpen])

  // 768–1023px 仍保留左栏，但右栏会把正文挤到 340px：默认收起，需要时再开。
  useEffect(() => {
    if (isNarrow) setPanelOpen(false)
  }, [isNarrow, setPanelOpen])

  const sessionsQuery = useInfiniteQuery({
    queryKey: ['sessions', sessionSearch],
    queryFn: ({ pageParam }) =>
      api.listSessions({
        limit: 30,
        cursor: pageParam,
        q: sessionSearch.trim() || undefined,
      }),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
    // 搜索时保留上一页内容，输入过程中列表不闪空。
    placeholderData: (previous) => previous,
  })
  const projectsQuery = useQuery({
    queryKey: ['projects'],
    queryFn: api.listProjects,
  })
  // 归档：目录是系统按周建的（只读），归档会话单独拉——活跃列表里不混进它们。
  const foldersQuery = useQuery({
    queryKey: ['session-folders'],
    queryFn: () => api.listSessionFolders(),
  })
  const archivedQuery = useQuery({
    // 搜索时归档区也跟着过滤：不然输入关键词后归档里还挂着一堆不相关的会话。
    queryKey: ['sessions-archived', sessionSearch],
    queryFn: () =>
      api.listSessions({
        archived: true,
        limit: 200,
        q: sessionSearch.trim() || undefined,
      }),
  })
  // 会话级状态合并成一条 pulse（status/inbox/审批/提问/goal/todos），
  // 页面在后台时自动停掉轮询。
  const pulseQuery = useSessionPulse(activeSessionId)
  const pulse = pulseQuery.data
  const serverStatus = pulse?.status
  const inboxItems = pulse?.inbox ?? []
  const pendingApprovals = pulse?.approvals ?? []
  const pendingQuestions = pulse?.questions ?? []
  const goal = pulse?.goal
  const todos = pulse?.todos ?? []
  const contextHealth = pulse?.context_health
  // 跨会话待办（顶栏待办中心 + 标题角标）。
  const pendingQuery = usePendingCenter()
  const workspacesQuery = useQuery({
    queryKey: ['workspaces'],
    queryFn: api.workspaces,
    enabled: projectDialogOpen,
  })
  const modelsQuery = useQuery({
    queryKey: ['models'],
    queryFn: api.models,
    staleTime: 60_000,
  })
  const graphModelsQuery = useQuery({
    queryKey: ['graph-models'],
    queryFn: api.listGraphModels,
    staleTime: 60_000,
  })
  const agentSettingsQuery = useQuery({
    queryKey: ['settings-agent'],
    queryFn: api.agentSettings,
    retry: false,
  })
  const catalogQuery = useQuery({
    queryKey: ['catalog'],
    queryFn: api.catalog,
    staleTime: 60_000,
  })
  const healthQuery = useQuery({
    queryKey: ['health'],
    queryFn: api.health,
    refetchInterval: document.visibilityState === 'visible' ? 30_000 : false,
    retry: false,
  })

  // 思考强度：只列当前型号支持的档位（目录能力优先，其次部署上写的 caps）。
  const effortInfo = useMemo(
    () => effortInfoFor(catalogQuery.data, modelsQuery.data, selectedModel),
    [catalogQuery.data, modelsQuery.data, selectedModel],
  )
  const effortOptions = useMemo(() => effortOptionsFor(effortInfo), [effortInfo])
  // 型号换了以后原来那个档位可能已经不支持了：这时退回「默认」，
  // 不带着非法档位发请求（网关会直接 400）。
  const effectiveEffort = useMemo(
    () => normalizeEffort(reasoningEffort, effortInfo),
    [reasoningEffort, effortInfo],
  )
  const requestParams = useMemo(
    () => (effectiveEffort ? { reasoning_effort: effectiveEffort } : undefined),
    [effectiveEffort],
  )
  const messagesQuery = useQuery({
    queryKey: ['messages', activeSessionId],
    queryFn: () => api.listMessages(activeSessionId ?? '', { limit: MESSAGE_PAGE_SIZE }),
    enabled: Boolean(activeSessionId),
  })
  // 更早的消息单独攒着（不放进 query 缓存：翻页只在用户点「加载更早」时发生）。
  const [earlierMessages, setEarlierMessages] = useState<Message[]>([])
  const [earlierCursor, setEarlierCursor] = useState<string | null>(null)
  const [loadingEarlier, setLoadingEarlier] = useState(false)
  const {
    streamFor,
    createdSessionId,
    clearCreatedSession,
    send,
    decideTool,
    answerQuestion,
    stop,
    reset,
    dispatchEvent,
    mergeHead,
    isLocalStreaming,
  } = useChatStream({
    onSettled: () => {
      // 一轮结束后所有会被这一轮改动的服务端视图都要失效：
      // 轨迹/用量按 turn 聚合，文件树与 Worktree 会被工具写入改掉。
      // 只 invalidation 不等待，当前打开的视图会自己重新拉取。
      for (const queryKey of [
        ['messages'],
        ['sessions'],
        ['pulse'],
        ['pending'],
        ['turns'],
        ['turn-files'],
        ['worktree'],
        ['trajectory'],
        ['usage-turns'],
        ['files'],
        ['file'],
        ['file-diff'],
      ]) {
        void queryClient.invalidateQueries({ queryKey })
      }
    },
  })
  // 当前会话的流式状态：按会话取，取不到就是空状态。
  // 别的会话正在生成时，这里永远是空——它的正文只会出现在它自己的会话里。
  const state = streamFor(activeSessionId)
  const isStreaming = state.status === 'streaming'
  const localStreaming = isLocalStreaming(activeSessionId)
  const pendingUser = pendingUsers[streamKey(activeSessionId)] ?? null
  /** 清掉某个会话的「刚发出还没落库」气泡。 */
  const clearPendingUser = useCallback((sessionId: string | null) => {
    const key = streamKey(sessionId)
    setPendingUsers((current) => {
      if (!(key in current)) return current
      const next = { ...current }
      delete next[key]
      return next
    })
  }, [])
  /** 当前会话的待发气泡（发送时先占位，历史回来后被真实消息替换）。 */
  const setPendingUser = useCallback(
    (text: string | null) => {
      if (text === null) {
        clearPendingUser(activeSessionId)
        return
      }
      const key = streamKey(activeSessionId)
      setPendingUsers((current) => ({ ...current, [key]: text }))
    },
    [activeSessionId, clearPendingUser],
  )
  /** 新会话建好了：把「还没落库」的那条待发气泡迁到真实会话上。 */
  const claimPendingUser = useCallback((sessionId: string) => {
    setPendingUsers((current) => {
      const text = current[PENDING_KEY]
      if (text === undefined) return current
      const next = { ...current, [sessionId]: text }
      delete next[PENDING_KEY]
      return next
    })
  }, [])
  /** 人工重置上下文（/reset、poisoned 横幅共用；工作令牌会话会被服务端 403）。 */
  const resetContextNow = useCallback(async () => {
    if (!activeSessionId) {
      setRestError('先选择一个会话再重置上下文')
      return
    }
    if (
      typeof window !== 'undefined' &&
      !window.confirm(
        '重置这个会话的上下文？\n\n模型会从零开始，看不到之前的对话；工作区文件、git 分支和 worktree 保持不动。',
      )
    ) {
      return
    }
    try {
      const result = await api.resetSessionContext(activeSessionId)
      setNotice(`已重置上下文：${result.dropped_items} 条历史不再发给模型，工作区文件保留`)
      await queryClient.invalidateQueries({ queryKey: ['messages'] })
      await queryClient.invalidateQueries({ queryKey: ['pulse', activeSessionId] })
      await invalidateSessionLists(queryClient)
    } catch (err) {
      setRestError(err instanceof Error ? err.message : '重置上下文失败')
    }
  }, [activeSessionId, queryClient])

  // 会话同步：另一台设备或后台 runner 在生成时，本端也实时收到正文与状态事件。
  // 本端正在流式生成时仍以 POST 通道为准（同一段正文不折两次）。
  const localRequestId = state.generationId
    ? state.generationId.slice(state.generationId.lastIndexOf(':') + 1)
    : null
  localStreamingRef.current = localStreaming
  useSessionSync({
    sessionId: activeSessionId,
    // 同步帧只折叠进它自己那一桶：会话 id 由订阅方按建立连接时的会话给出，
    // 切到 B 时 A 的帧（哪怕是切换瞬间在途的那几帧）也只会写进 A 的桶。
    dispatchEvent,
    mergeHead,
    localRequestId,
    latestStreamSeq: serverStatus?.latest_stream_seq,
    remoteRunning: serverStatus?.running ?? false,
    resyncKey: syncResync.key,
    // 回到前台：先接最近一段（界面马上有内容），这一轮较早的部分后台补齐后并进来。
    resync: syncResync.range,
    // 从后台回来时，这一轮是自己的，但必须靠同步流整轮重放，不能按 request_id 跳过。
    ignoreLocalRequestId: syncResync.key > 0,
    onFinished: () => {
      // 后台这一轮在同步流里结束了：丢掉本地实时半成品，按库里的最终消息收尾。
      reset(activeSessionId)
      void queryClient.invalidateQueries({ queryKey: ['messages', activeSessionId] })
      void queryClient.invalidateQueries({ queryKey: ['turns', activeSessionId] })
      void queryClient.invalidateQueries({ queryKey: ['turn-files', activeSessionId] })
      invalidateSessionLists(queryClient)
    },
    // 状态还没拿到就先不订阅：否则会从 0 回放整段历史，把旧轮次重放成「正在生成」
    enabled:
      Boolean(activeSessionId) &&
      !localStreaming &&
      serverStatus?.latest_stream_seq !== undefined,
    onRefresh: () => {
      void queryClient.invalidateQueries({ queryKey: ['messages', activeSessionId] })
      invalidateSessionLists(queryClient)
      void queryClient.invalidateQueries({ queryKey: ['pulse', activeSessionId] })
      void queryClient.invalidateQueries({ queryKey: ['pending'] })
    },
  })

  // 页面从后台回来：服务端可能还在跑。正在跑就从这一轮开头重放同步流；
  // 已经结束则直接刷新消息收尾。旧实现回来只会看到「连接中断，请重新生成」。
  useEffect(() => {
    const onVisibilityChange = () => {
      if (document.visibilityState !== 'visible' || !activeSessionId) return
      void (async () => {
        try {
          const status = await api.getSessionStatus(activeSessionId)
          if (localStreamingRef.current) return
          void queryClient.invalidateQueries({ queryKey: ['pulse', activeSessionId] })
          // 只清这个会话的半成品：回前台按同步流整轮重放，别的会话不受影响。
          reset(activeSessionId)
          if (status.running) {
            const start = status.running_turn_start_seq ?? status.latest_stream_seq ?? 1
            // 这一轮的范围交给同步流：它先接最近一段、其余在后台补齐。
            // （掉线期间的帧在实时通道里不补发，只能靠会话日志重放。）
            setSyncResync((current) => ({
              key: current.key + 1,
              range: {
                sessionId: activeSessionId,
                from: Math.max(0, start - 1),
                latest: status.latest_stream_seq ?? start,
              },
            }))
            setNotice(
              status.detached
                ? '后台仍在生成这一轮，已恢复同步'
                : '已恢复同步这一轮',
            )
          } else {
            void queryClient.invalidateQueries({ queryKey: ['messages', activeSessionId] })
            void queryClient.invalidateQueries({ queryKey: ['turns', activeSessionId] })
            invalidateSessionLists(queryClient)
          }
        } catch {
          /* 状态查询失败就保持原样，兜底轮询会补上 */
        }
      })()
    }
    document.addEventListener('visibilitychange', onVisibilityChange)
    return () => document.removeEventListener('visibilitychange', onVisibilityChange)
  }, [activeSessionId, queryClient, reset])


  // 图工具结果携带最新快照（meta.graph）：直接写入查询缓存，避免等轮询间隔。
  const latestGraph = useMemo(() => {
    for (let index = state.tools.length - 1; index >= 0; index -= 1) {
      const graph = state.tools[index]?.meta?.graph
      if (graph && typeof graph === 'object') return graph as GraphSnapshot
    }
    return null
  }, [state.tools])

  useEffect(() => {
    if (!activeSessionId || !latestGraph) return
    queryClient.setQueryData(['session-graph', activeSessionId], latestGraph)
  }, [activeSessionId, latestGraph, queryClient])

  const sessions = useMemo(() => {
    const seen = new Set<string>()
    const items: Session[] = []
    for (const page of sessionsQuery.data?.pages ?? []) {
      for (const session of page.items) {
        if (seen.has(session.id)) continue
        seen.add(session.id)
        items.push(session)
      }
    }
    return items
  }, [sessionsQuery.data])
  /** 延迟删除中的会话先在列表里隐藏，撤销后自然回来。 */
  const visibleSessions = useMemo(
    () => (pendingDelete ? sessions.filter((session) => session.id !== pendingDelete.id) : sessions),
    [pendingDelete, sessions],
  )
  const projects = projectsQuery.data?.items ?? []
  const archiveGroups = useMemo(
    () =>
      groupArchives(
        foldersQuery.data?.items ?? [],
        archivedQuery.data?.items ?? [],
      ),
    [foldersQuery.data, archivedQuery.data],
  )
  const latestMessages = messagesQuery.data?.items ?? []
  const messages = useMemo(
    () => mergeEarlierMessages(earlierMessages, latestMessages),
    [earlierMessages, latestMessages],
  )
  // 工具集由服务端按步骤捕获（DSH 的 ToolStep）：前端不再声明 tools，传了会被 400。
  const activeSession = useMemo(
    () =>
      sessions.find((session) => session.id === activeSessionId) ??
      // 归档会话也能打开（点开看一眼历史），标题/模型照旧从这条记录取。
      (archivedQuery.data?.items ?? []).find((session) => session.id === activeSessionId),
    [sessions, activeSessionId, archivedQuery.data],
  )
  const pendingCallIds = useMemo(
    () =>
      new Set([
        ...pendingApprovals.map((item) => item.call_id),
        // 提问也在等人：这两个集合一起决定「哪些工具调用要保留卡片」。
        ...pendingQuestions.map((item) => item.call_id),
      ]),
    [pendingApprovals, pendingQuestions],
  )
  // 状态四字段（规格 §2.9）：把「在跑」「等人确认」「完成未读」「失败未读」拆开。
  // 单靠 isStreaming 会把「审批挂起、在等你点按钮」显示成「正在生成」。
  const sessionStatus = useMemo(
    () =>
      deriveSessionStatus({
        running: isStreaming || Boolean(serverStatus?.running),
        pendingApprovals,
        pendingQuestions,
      }),
    [isStreaming, pendingApprovals, pendingQuestions, serverStatus?.running],
  )

  // 切会话/刷新最新一页时丢掉已加载的更早页（游标属于上一页数据）
  useEffect(() => {
    setEarlierMessages([])
    setEarlierCursor(null)
  }, [activeSessionId])

  const handleLoadEarlier = useCallback(async () => {
    const cursor = earlierCursor ?? messagesQuery.data?.next_cursor ?? null
    if (!activeSessionId || !cursor || loadingEarlier) return
    setLoadingEarlier(true)
    try {
      const page = await api.listMessages(activeSessionId, {
        before: cursor,
        limit: MESSAGE_PAGE_SIZE,
      })
      setEarlierMessages((prev) => {
        const seen = new Set(page.items.map((message) => message.id))
        return [...page.items, ...prev.filter((message) => !seen.has(message.id))]
      })
      setEarlierCursor(page.next_cursor ?? null)
    } catch (err) {
      setRestError(err instanceof Error ? err.message : '加载更早的消息失败')
    } finally {
      setLoadingEarlier(false)
    }
  }, [activeSessionId, earlierCursor, messagesQuery.data?.next_cursor, loadingEarlier])

  // ---- 轮次导航 ----
  // 序号与列表来自服务端整会话索引：只加载最新一页时，编号不会从 1 重新开始，
  // 更早的轮次也仍然出现在列表里（点击时会按需把那一页取回来）。
  const turnsQuery = useQuery({
    queryKey: ['turns', activeSessionId],
    queryFn: () => api.listTurns(activeSessionId ?? ''),
    enabled: Boolean(activeSessionId),
    refetchInterval: isStreaming ? 5_000 : false,
  })
  // 产出文件也走整会话聚合：轮次导航能列出更早的轮次，产出卡片也得跟上，
  // 否则「第 2 轮做了三份文档」在只加载最新一页时是空白。
  const turnFilesQuery = useQuery({
    queryKey: ['turn-files', activeSessionId],
    queryFn: () => api.turnFiles(activeSessionId ?? ''),
    enabled: Boolean(activeSessionId),
    refetchInterval: isStreaming ? 5_000 : false,
  })
  const turns = useMemo(() => {
    const items = turnsQuery.data?.items ?? []
    if (items.length === 0) {
      // 会话刚建立、还没有落库消息：退回本地推断，保证「第 1 轮」当场可见。
      return buildTurnIndex(messages, {
        liveTurnId: isStreaming ? state.generationId : null,
        liveStatus: state.status,
      })
    }
    const server: TurnEntry[] = items.map((item) => ({
      turnId: item.turn_id,
      index: item.index,
      anchorMessageId: null,
      firstUserText: item.first_user_text,
      createdAt: item.created_at,
      status: item.status,
      live: false,
    }))
    const liveTurnId = isStreaming ? state.generationId : null
    if (liveTurnId && !server.some((turn) => turn.turnId === liveTurnId)) {
      server.push({
        turnId: liveTurnId,
        index: server.length + 1,
        anchorMessageId: null,
        firstUserText: '',
        createdAt: '',
        status: 'streaming',
        live: true,
      })
    } else if (liveTurnId) {
      const existing = server.find((turn) => turn.turnId === liveTurnId)
      if (existing) {
        existing.live = true
        existing.status = 'streaming'
      }
    }
    return server
  }, [turnsQuery.data, messages, state.generationId, state.status, isStreaming])
  const [activeTurnId, setActiveTurnId] = useState<string | null>(null)
  const [jumpRequest, setJumpRequest] = useState<TurnJumpRequest | null>(null)
  /** 列表是否离开底部（决定「回到最新」是否出现）。 */
  const [awayFromBottom, setAwayFromBottom] = useState(false)
  const setScrollAnchor = useScrollAnchorStore((store) => store.setAnchor)
  const getScrollAnchor = readScrollAnchor

  /** 已加载的消息里有没有这一轮（决定跳转前要不要先取更早的页）。 */
  const hasTurnLoaded = useCallback(
    (turnId: string) => messages.some((message) => message.turn_id === turnId),
    [messages],
  )

  /** 按需向前翻页，直到目标轮次进入已加载消息（有界，避免一次点穿整段历史）。 */
  const ensureTurnLoaded = useCallback(
    async (turnId: string): Promise<boolean> => {
      if (!activeSessionId || hasTurnLoaded(turnId)) return true
      let cursor = earlierCursor ?? messagesQuery.data?.next_cursor ?? null
      let pages = 0
      setLoadingEarlier(true)
      try {
        while (cursor && pages < 30) {
          const page = await api.listMessages(activeSessionId, {
            before: cursor,
            limit: MESSAGE_PAGE_SIZE,
          })
          setEarlierMessages((prev) => {
            const seen = new Set(page.items.map((message) => message.id))
            return [...page.items, ...prev.filter((message) => !seen.has(message.id))]
          })
          cursor = page.next_cursor ?? null
          setEarlierCursor(cursor)
          pages += 1
          if (page.items.some((message) => message.turn_id === turnId)) return true
        }
        return false
      } catch (err) {
        setRestError(err instanceof Error ? err.message : '加载更早的轮次失败')
        return false
      } finally {
        setLoadingEarlier(false)
      }
    },
    [activeSessionId, earlierCursor, hasTurnLoaded, messagesQuery.data?.next_cursor],
  )

  const jumpToTurn = useCallback(
    (turnId: string) => {
      if (hasTurnLoaded(turnId)) {
        setJumpRequest((previous) => ({ turnId, nonce: (previous?.nonce ?? 0) + 1 }))
        return
      }
      setNotice('正在加载该轮次…')
      void ensureTurnLoaded(turnId).then((found) => {
        setNotice(found ? null : '没有找到这一轮的消息')
        if (found) setJumpRequest((previous) => ({ turnId, nonce: (previous?.nonce ?? 0) + 1 }))
      })
    },
    [ensureTurnLoaded, hasTurnLoaded],
  )
  const jumpToLatest = useCallback(() => {
    const last = turns[turns.length - 1]
    if (!last) return
    setJumpRequest((previous) => ({
      turnId: last.turnId,
      nonce: (previous?.nonce ?? 0) + 1,
      latest: true,
    }))
  }, [turns])

  // 换会话：重置当前轮与待跳转请求
  useEffect(() => {
    setActiveTurnId(null)
    setJumpRequest(null)
  }, [activeSessionId])

  // 每个会话只在切过去那一刻取一次锚点快照：之后滚动会不断写锚点，
  // 若继续订阅就会在还原中途被自己的写入触发，来回拉扯。
  const restoreAnchorRef = useRef<{
    sessionId: string | null
    anchor: { turnId: string; offset: number } | null
  } | null>(null)
  if (!restoreAnchorRef.current || restoreAnchorRef.current.sessionId !== activeSessionId) {
    restoreAnchorRef.current = {
      sessionId: activeSessionId,
      anchor: getScrollAnchor(activeSessionId),
    }
  }
  const restoreAnchor = restoreAnchorRef.current.anchor

  // 列表回传的是「贴着底部」，按钮要看的是它的反面
  const handleFollowChange = useCallback((stick: boolean) => setAwayFromBottom(!stick), [])

  const handleJumped = useCallback((turnId: string) => {
    setActiveTurnId(turnId)
  }, [])

  const handleReadingAnchor = useCallback(
    (anchor: { turnId: string; offset: number }) => {
      if (activeSessionId) setScrollAnchor(activeSessionId, anchor)
    },
    [activeSessionId, setScrollAnchor],
  )

  // 模型选择只认 provider/model：旧的别名（含持久化的）自动解析成首个部署
  useEffect(() => {
    const data = modelsQuery.data
    if (!data) return
    if (selectedModel && data.aliases?.[selectedModel]?.length) {
      const deployment = data.aliases[selectedModel][0]
      setSelectedModel(`${deployment.provider}/${deployment.model}`)
      return
    }
    if (selectedModel) return
    const fallbackAlias = data.default ?? Object.keys(data.aliases ?? {})[0]
    const deployment = fallbackAlias ? data.aliases[fallbackAlias]?.[0] : null
    if (deployment) {
      setSelectedModel(`${deployment.provider}/${deployment.model}`)
      return
    }
    const vendor = catalogQuery.data?.vendors.find(
      (item) => item.available && item.models.length,
    )
    if (vendor) setSelectedModel(`${vendor.provider}/${vendor.models[0].id}`)
  }, [modelsQuery.data, catalogQuery.data, selectedModel, setSelectedModel])

  // 深链：?session=<id> 直接选中该会话（分享/验收用）
  useEffect(() => {
    const requested = new URLSearchParams(window.location.search).get('session')
    if (requested) setActiveSessionId(requested)
    // 只在挂载时读一次
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // active session 始终同步到 URL：刷新后不会被旧的 ?session 拉回别的会话
  useEffect(() => {
    const url = new URL(window.location.href)
    if (activeSessionId) url.searchParams.set('session', activeSessionId)
    else url.searchParams.delete('session')
    const next = `${url.pathname}${url.search}${url.hash}`
    if (`${window.location.pathname}${window.location.search}${window.location.hash}` !== next) {
      window.history.replaceState(null, '', next)
    }
  }, [activeSessionId])

  // 本端新建了会话就切过去（只在「当时还没有会话」的空白视图里才会自动切）。
  //
  // 旧实现监听 `state.sessionId` 并无条件改 activeSessionId：任何会话的
  // `session.started` 都会把界面硬拉回去，于是 A 正在生成时切到 B，界面被拉回 A，
  // A 的正文看起来就渲染在 B 里。现在归属在发请求时就钉住了（见 useChatStream），
  // 这里只处理「无会话 → 新会话」这一种跳转，并且不改别的会话。
  useEffect(() => {
    if (!createdSessionId) return
    claimPendingUser(createdSessionId)
    if (!activeSessionId) setActiveSessionId(createdSessionId)
    clearCreatedSession()
  }, [
    createdSessionId,
    activeSessionId,
    setActiveSessionId,
    clearCreatedSession,
    claimPendingUser,
  ])

  // 历史里已经出现这条用户消息了，就把本地那份撤掉
  useEffect(() => {
    if (!pendingUser) return
    const found = messages.some(
      (message) => message.role === 'user' && messageText(message) === pendingUser,
    )
    if (found) setPendingUser(null)
  }, [messages, pendingUser])

  // 历史里已经有这条**助手**消息了，撤掉流式块。
  //
  // 必须判 role：注入进来的 user 消息（插话、goal round）也会带自己的 id 落库，
  // 只按 id 命中就撤流式块，会把「用户插了一句话」误当成「回答已经落库」，
  // 于是正在流式生成的回答被整块撤掉、界面变空（判据 5 的前端侧）。
  //
  // `state` 已经是当前会话自己的流，所以这里的判据只会拿当前会话的消息去比对。
  useEffect(() => {
    if (streamRetention({ messageId: state.messageId, messages }) === 'drop') {
      setPendingUser(null)
      reset(activeSessionId)
    }
  }, [messages, state.messageId, activeSessionId, reset, setPendingUser])

  const handleSelect = useCallback(
    (id: string) => {
      // 只切视图：不动流状态，也不清待发气泡——它们都是按会话存的。
      // A 正在生成时切到 B，A 继续跑；切回 A 还能接着看（服务端本来也不会因为没人看就中断）。
      setActiveSessionId(id)
      setRestError(null)
      setSettingsOpen(false)
    },
    [setActiveSessionId],
  )

  const handleCreate = useCallback(async () => {
    setRestError(null)
    setSettingsOpen(false)
    try {
      const session = await api.createSession({
        ...(selectedModel ? { model: selectedModel } : {}),
        ...(graphModelId ? { graph_model_id: graphModelId } : {}),
      })
      setActiveSessionId(session.id)
      await invalidateSessionLists(queryClient)
    } catch (err) {
      setRestError(err instanceof Error ? err.message : '新建会话失败')
    }
  }, [selectedModel, graphModelId, setActiveSessionId, queryClient])

  const handleCreateInProject = useCallback(
    async (projectId: string) => {
      setRestError(null)
      setSettingsOpen(false)
      setProjectDialogOpen(false)
      try {
        const session = await api.createSession({
          project_id: projectId,
          ...(selectedModel ? { model: selectedModel } : {}),
          ...(graphModelId ? { graph_model_id: graphModelId } : {}),
        })
        setActiveSessionId(session.id)
        await queryClient.invalidateQueries({ queryKey: ['projects'] })
        await invalidateSessionLists(queryClient)
      } catch (err) {
        setRestError(err instanceof Error ? err.message : '新建项目对话失败')
      }
    },
    [selectedModel, graphModelId, setActiveSessionId, queryClient],
  )

  const changeApprovalMode = useCallback(
    async (mode: 'manual' | 'auto' | 'partition' | 'always') => {
      const base = agentSettingsQuery.data
      if (!base) return
      try {
        await api.putAgent({ ...base, approval_mode: mode })
        await queryClient.invalidateQueries({ queryKey: ['settings-agent'] })
      } catch (err) {
        setRestError(err instanceof Error ? err.message : '切换审批模式失败')
      }
    },
    [agentSettingsQuery.data, queryClient],
  )

  const handleProjectCreated = useCallback(
    async (project: Project) => {
      setProjectDialogOpen(false)
      await queryClient.invalidateQueries({ queryKey: ['projects'] })
      await handleCreateInProject(project.id)
    },
    [handleCreateInProject, queryClient],
  )

  const handleRename = useCallback(
    async (id: string, title: string) => {
      setRestError(null)
      try {
        await api.updateSession(id, { title })
        await invalidateSessionLists(queryClient)
      } catch (err) {
        setRestError(err instanceof Error ? err.message : '重命名失败')
      }
    },
    [queryClient],
  )

  const handleSyncProject = useCallback(
    async (projectId: string) => {
      setRestError(null)
      setNotice(null)
      try {
        const result = await api.syncProject(projectId)
        setNotice(
          `项目已同步到 ${result.head.slice(0, 7)}；已有会话的 worktree 不变，新建会话使用新基线。`,
        )
        await queryClient.invalidateQueries({ queryKey: ['projects'] })
        await invalidateSessionLists(queryClient)
      } catch (err) {
        setRestError(err instanceof Error ? err.message : '同步项目失败')
      }
    },
    [queryClient],
  )

  /** 真正落库删除；调用前界面已经把这一行藏起来了（可撤销窗口结束）。 */
  const commitDelete = useCallback(
    async (id: string) => {
      setRestError(null)
      try {
        try {
          await api.deleteSession(id)
        } catch (err) {
          // 有未合并提交时网关返回 409：确认后才带 confirm 再删一次
          const message = err instanceof Error ? err.message : ''
          if (!message.includes('未合并')) throw err
          if (!window.confirm(`${message}\n\n仍然删除这个会话？`)) {
            await invalidateSessionLists(queryClient)
            return
          }
          await api.deleteSession(id, { confirm: true })
        }
        // 会话没了，它那一桶流状态与待发气泡也一起丢掉（别的会话不动）
        reset(id)
        clearPendingUser(id)
        if (id === activeSessionId) setActiveSessionId(null)
        await invalidateSessionLists(queryClient)
        // 项目卡片上的会话计数来自 projects 查询；删除会话后必须一起刷新
        await queryClient.invalidateQueries({ queryKey: ['projects'] })
        await queryClient.invalidateQueries({ queryKey: ['pending'] })
      } catch (err) {
        setRestError(err instanceof Error ? err.message : '删除会话失败')
      }
    },
    [activeSessionId, setActiveSessionId, clearPendingUser, queryClient, reset],
  )
  const commitDeleteRef = useRef(commitDelete)
  useEffect(() => {
    commitDeleteRef.current = commitDelete
  }, [commitDelete])

  /** 删除先藏 6 秒：期间可以撤销，超时才真正落库。 */
  const handleDelete = useCallback(
    (id: string) => {
      const title =
        sessions.find((session) => session.id === id)?.title || '未命名会话'
      const previous = pendingDeleteRef.current
      if (deleteTimerRef.current !== null) {
        window.clearTimeout(deleteTimerRef.current)
        deleteTimerRef.current = null
      }
      if (previous && previous.id !== id) {
        // 连续删除两条：前一条立即落库，避免撤销窗口互相覆盖。
        setPendingDelete(null)
        pendingDeleteRef.current = null
        void commitDeleteRef.current(previous.id)
      }
      pendingDeleteRef.current = { id, title }
      setPendingDelete({ id, title })
      deleteTimerRef.current = window.setTimeout(() => {
        deleteTimerRef.current = null
        pendingDeleteRef.current = null
        setPendingDelete(null)
        void commitDeleteRef.current(id)
      }, 6_000)
    },
    [sessions],
  )

  const undoDelete = useCallback(() => {
    if (deleteTimerRef.current !== null) {
      window.clearTimeout(deleteTimerRef.current)
      deleteTimerRef.current = null
    }
    pendingDeleteRef.current = null
    setPendingDelete(null)
  }, [])

  useEffect(
    () => () => {
      if (deleteTimerRef.current !== null) window.clearTimeout(deleteTimerRef.current)
    },
    [],
  )

  // 「继续目标」是 paused / disarmed 状态下唯一的续行入口：先 resume 把 phase 拉回
  // active 并 arm，再立刻发一条消息真正拉起一轮（goal 的自动续行只在 turn.end 之后
  // 由 driver 决定，光 resume 不会开跑）。
  const handleContinueGoal = useCallback(() => {
    if (!activeSessionId || isStreaming) return
    setNotice(null)
    void (async () => {
      try {
        const result = await api.goalAction(activeSessionId, 'resume')
        if (!result.goal) {
          setNotice('当前会话没有 goal')
          return
        }
        setNotice(goalResumeNotice(result.goal.rounds_started, result.goal.max_rounds))
      } catch (err) {
        setRestError(err instanceof Error ? err.message : '恢复 goal 失败')
        return
      }
      // 先发消息、不 await 任何刷新：发消息才是拉起新一轮的关键动作，等 pulse 重取
      // 再发的话，页面切后台时那个 await 会挂住，消息就永远发不出去（线上 13:38 那次）。
      setPendingUser('继续推进当前目标…')
      void send({
        text: '继续推进当前目标。先核对 goal 状态和已有证据，再执行下一步；不要重复已完成的工作。',
        sessionId: activeSessionId,
        model: selectedModel,
        params: requestParams,
      })
      void queryClient.invalidateQueries({ queryKey: ['pulse', activeSessionId] })
    })()
  }, [
    activeSessionId,
    isStreaming,
    selectedModel,
    requestParams,
    send,
    queryClient,
  ])

  // 「暂停续行 / 恢复续行」开关只在 goal 是 active 且已 armed 时显示（SessionStatusStrip
  // 的 showGoalPauseToggle）；paused / disarmed 的恢复统一走「继续目标」（resume + 发消息）。
  const handleToggleGoal = useCallback(async () => {
    if (!activeSessionId) return
    const armed = goal?.armed ?? false
    // paused 是 phase 层面的暂停，armed 可能还是 true（cancel → pause 只改 phase）：
    // 这时按钮要走 resume 把 phase 拉回 active，而不是再 pause 一次。
    const paused = goal?.goal?.phase === 'paused'
    const action = armed && !paused ? 'pause' : 'resume'
    try {
      await api.goalAction(activeSessionId, action)
      // 续行开关只影响「本轮结束后是否自动续」，跟当前是否在生成无关，
      // 所以这里不再因为 isStreaming 直接 return（以前会静默无反应）。
      setNotice(action === 'pause' ? '已暂停续行' : '已恢复续行')
      await queryClient.invalidateQueries({ queryKey: ['pulse', activeSessionId] })
    } catch (err) {
      setRestError(err instanceof Error ? err.message : '切换 goal 续行失败')
    }
  }, [activeSessionId, goal?.armed, goal?.goal?.phase, queryClient])

  // 单文件上限：先用默认值挡一次，服务端的 413 才是最终依据（配置可能被改过）。
  const maxAttachmentBytes = DEFAULT_MAX_BYTES

  /** 选/拖/粘贴进来的一批文件：先本地验收，再进待发列表。 */
  const handlePickFiles = useCallback((files: File[]) => {
    setRestError(null)
    const accepted: PendingAttachment[] = []
    for (const file of files) {
      const verdict = checkFile(file, maxAttachmentBytes)
      if (!verdict.ok) {
        setRestError(verdict.reason)
        continue
      }
      attachmentSeq.current += 1
      accepted.push(makePending(file, attachmentSeq.current))
    }
    if (accepted.length > 0) setAttachments((current) => [...current, ...accepted])
  }, [maxAttachmentBytes])

  const handleRemoveAttachment = useCallback((id: string) => {
    setAttachments((current) => {
      const target = current.find((item) => item.id === id)
      if (target?.previewUrl) URL.revokeObjectURL(target.previewUrl)
      return current.filter((item) => item.id !== id)
    })
  }, [])

  /** 一次清空：选错一整批时不用逐个点。 */
  const handleClearAttachments = useCallback(() => {
    setAttachments((current) => {
      for (const item of current) {
        if (item.previewUrl) URL.revokeObjectURL(item.previewUrl)
      }
      return []
    })
  }, [])

  /** 没有会话时先建一个：上传接口要求 session_id。 */
  const ensureSession = useCallback(async (): Promise<string | null> => {
    if (activeSessionId) return activeSessionId
    const session = await api.createSession({
      ...(selectedModel ? { model: selectedModel } : {}),
      ...(graphModelId ? { graph_model_id: graphModelId } : {}),
    })
    claimPendingUser(session.id)
    setActiveSessionId(session.id)
    return session.id
  }, [activeSessionId, selectedModel, graphModelId, setActiveSessionId, claimPendingUser])

  /** 把输入框里的内容设为 goal；没有输入时退回会话标题。 */
  const handleSetGoal = useCallback(async () => {
    if (isStreaming) return
    setRestError(null)
    try {
      const sessionId = await ensureSession()
      if (!sessionId) {
        setRestError('无法创建会话，目标没有保存')
        return
      }
      const objective =
        draft.trim() || activeSession?.title?.trim() || '完成当前任务'
      const result = await api.goalAction(sessionId, 'create', { objective })
      await queryClient.invalidateQueries({ queryKey: ['goal', sessionId] })
      setNotice(goalCreateNotice(result.goal?.max_rounds))
    } catch (err) {
      setRestError(err instanceof Error ? err.message : '创建目标失败')
    }
  }, [activeSession?.title, draft, ensureSession, isStreaming, queryClient])

  /** 依次上传待发附件，返回可放进请求的引用分段。失败直接抛出（界面报错）。 */
  const uploadPending = useCallback(
    async (sessionId: string, pending: PendingAttachment[]): Promise<ChatRequestContent[]> => {
      const parts: ChatRequestContent[] = []
      setUploading(pending.length)
      try {
        for (const item of pending) {
          const uploaded: Attachment = await api.uploadAttachment(sessionId, item.file)
          parts.push(attachmentPart(uploaded))
        }
      } finally {
        setUploading(0)
      }
      return parts
    },
    [],
  )

  const handleSend = useCallback(async () => {
    const text = draft.trim()
    // 只有附件也能发（上传完就是一条带图/带文件的消息）。
    if (!text && attachments.length === 0) return
    setNotice(null)
    if (text === '/compact') {
      setDraft(activeSessionId, '')
      if (!activeSessionId) {
        setRestError('先选择一个会话再压缩')
        return
      }
      try {
        const result = await api.compactSession(activeSessionId)
        setNotice(`已压缩 ${result.dropped_items} 条历史，生成摘要 checkpoint`)
        await queryClient.invalidateQueries({ queryKey: ['messages'] })
        await invalidateSessionLists(queryClient)
      } catch (err) {
        setRestError(err instanceof Error ? err.message : '压缩失败')
      }
      return
    }
    if (text === '/reset' || text === '/reset-context') {
      setDraft(activeSessionId, '')
      await resetContextNow()
      return
    }
    if (text === '/goal' || text.startsWith('/goal ')) {
      setDraft(activeSessionId, '')
      if (!activeSessionId) {
        setRestError('先选择一个会话再创建目标')
        return
      }
      const objective = text.slice('/goal'.length).trim()
      if (!objective) {
        setRestError('用法：/goal <目标>')
        return
      }
      try {
        const result = await api.goalAction(activeSessionId, 'create', { objective })
        await queryClient.invalidateQueries({ queryKey: ['pulse', activeSessionId] })
        setNotice(goalCreateNotice(result.goal?.max_rounds))
      } catch (err) {
        setRestError(err instanceof Error ? err.message : '创建目标失败')
      }
      return
    }
    setDraft(activeSessionId, '')
    // 编辑并重发：把这次发送变成「回溯最后一轮 + 写入新用户消息」。
    const rewindTurnId =
      editingTurn && editingTurn.sessionId === activeSessionId ? editingTurn.turnId : undefined
    const rewindReason = rewindTurnId ? 'edit' : undefined
    setEditingTurn(null)
    // 只有附件时给气泡一个可读的占位文案，历史回来后被真实消息替换。
    setPendingUser(
      text ||
        (attachments.length > 0
          ? `已发送 ${attachments.length} 个附件：${attachments
              .map((item) => item.file.name)
              .join('、')}`
          : ''),
    )
    let parts: ChatRequestContent[] = []
    let sessionId = activeSessionId
    const pending = attachments
    if (pending.length > 0) {
      try {
        sessionId = await ensureSession()
        if (!sessionId) {
          setRestError('无法创建会话，附件没有发出去')
          return
        }
        parts = await uploadPending(sessionId, pending)
      } catch (err) {
        setRestError(err instanceof Error ? err.message : '附件上传失败')
        return
      }
      // 上传成功才清空：失败时保留列表，用户可以直接重发。
      for (const item of pending) {
        if (item.previewUrl) URL.revokeObjectURL(item.previewUrl)
      }
      setAttachments([])
    }
    const sending = send({
      text,
      attachments: parts,
      sessionId,
      model: selectedModel,
      params: requestParams,
      rewindTurnId,
      rewindReason,
    })
    if (rewindTurnId) {
      void queryClient.invalidateQueries({ queryKey: ['messages', sessionId] })
      void queryClient.invalidateQueries({ queryKey: ['turns', sessionId] })
    }
    await sending
  }, [
    draft,
    attachments,
    isStreaming,
    activeSessionId,
    editingTurn,
    selectedModel,
    requestParams,
    setDraft,
    send,
    queryClient,
    ensureSession,
    uploadPending,
  ])

  // 排队消息由网关自己派发（收件箱 runner），前端只负责刷新消息与状态。
  // 注意：后台一轮可能在两次状态轮询之间就跑完，所以「队列非空」也要持续刷新，
  // 队列清空时再补一次，否则界面会一直停在旧消息上。
  // 服务端的「新内容」信号：后台轮次可能在两次轮询之间结束，靠消息计数/最后一轮
  // 变化来触发刷新（不依赖前端是否真的看到过 running=true）。
  const servedSnapshotRef = useRef<string | null>(null)
  useEffect(() => {
    if (!activeSessionId || !serverStatus) return
    const snapshot = `${serverStatus.message_count ?? 0}:${serverStatus.last_turn_id ?? ''}`
    const previous = servedSnapshotRef.current
    servedSnapshotRef.current = snapshot
    if (previous === null || previous === snapshot) return
    void queryClient.invalidateQueries({ queryKey: ['messages', activeSessionId] })
    invalidateSessionLists(queryClient)
  }, [activeSessionId, serverStatus, queryClient])

  const handleStop = useCallback(() => {
    void stop(activeSessionId).then(({ discarded, goalPaused }) => {
      // 停止默认丢弃排队输入（DSH 的 keepInbox 语义）：丢了几条要说出来，
      // 否则用户以为排队的消息还在；取消任意一轮都会按 cancel → pause 把 active
      // 的 goal 暂停，也要如实说，否则用户只看到「已停止」，不知道续行已被关掉。
      const parts = ['已请求停止']
      if (discarded > 0) parts.push(`已丢弃 ${discarded} 条排队消息`)
      if (goalPaused) parts.push('目标已暂停，可点「继续目标」恢复')
      setNotice(parts.join('，'))
      // 暂停后的状态条要尽快出现（paused 状态条带恢复入口），不等下一轮轮询。
      if (goalPaused) void queryClient.invalidateQueries({ queryKey: ['pulse', activeSessionId] })
    })
  }, [stop, activeSessionId, queryClient])

  /**
   * 重新生成最后一轮。
   *
   * 关键差别：不再“把同一句话当新消息再发一遍”，而是让服务端先回溯这一轮，
   * 再写入原用户消息。历史里不会出现两条一样的提问，失败轮也会被清掉。
   */
  const handleRegenerate = useCallback(
    (turnId?: string) => {
      if (isStreaming || sessionStatus.pendingInteraction || !activeSessionId) {
        if (sessionStatus.pendingInteraction) setRestError('先处理挂起的审批或提问，再重新生成')
        return
      }
      const target = turnId ?? turns[turns.length - 1]?.turnId
      const lastTurnId = turns[turns.length - 1]?.turnId
      if (!target) return
      if (lastTurnId && target !== lastTurnId) {
        setRestError('只能重新生成最后一轮；更早的轮次请用编辑并重发或新建分支。')
        return
      }
      const userMessage = messages.find(
        (message) => message.turn_id === target && message.role === 'user',
      )
      const text = userMessage ? messageText(userMessage).trim() : ''
      if (!text) {
        setRestError('没有找到这一轮的用户消息，无法重新生成')
        return
      }
      setPendingUser(text)
      void send({
        text,
        sessionId: activeSessionId,
        model: selectedModel,
        params: requestParams,
        rewindTurnId: target,
      })
      void queryClient.invalidateQueries({ queryKey: ['messages', activeSessionId] })
      void queryClient.invalidateQueries({ queryKey: ['turns', activeSessionId] })
    },
    [
      isStreaming,
      sessionStatus.pendingInteraction,
      activeSessionId,
      turns,
      messages,
      send,
      selectedModel,
      requestParams,
      setPendingUser,
      queryClient,
    ],
  )

  /** 把最后一轮的用户消息放回输入框；发送时替换旧轮。 */
  const handleEditMessage = useCallback(
    (turnId: string, text: string) => {
      if (isStreaming || sessionStatus.pendingInteraction || !activeSessionId) return
      const lastTurnId = turns[turns.length - 1]?.turnId
      if (lastTurnId && turnId !== lastTurnId) {
        setRestError('只能编辑最后一轮')
        return
      }
      setEditingTurn({ sessionId: activeSessionId, turnId })
      setDraft(activeSessionId, text)
      window.setTimeout(() => document.getElementById('composer')?.focus(), 0)
    },
    [isStreaming, sessionStatus.pendingInteraction, activeSessionId, turns, setDraft],
  )

  /** 把挂起的审批/提问滚进视野（手机端待处理抽屉的「去处理」）。 */
  const handleResolvePending = useCallback(() => {
    const target = document.querySelector('[data-approval-pending]')
    target?.scrollIntoView({ behavior: 'smooth', block: 'center' })
    if (isMobile) setPanelDrawerOpen(false)
  }, [isMobile])

  /** 回答一条提问：先落库答案，再恢复那一轮。 */
  const handleAnswerQuestion = useCallback(
    async (inputId: string, callId: string, answer: string) => {
      if (decidingTool || isStreaming) return
      setDecidingTool(true)
      setRestError(null)
      try {
        await answerQuestion(inputId, callId, answer, {
          sessionId: activeSessionId ?? state.sessionId,
          model: selectedModel,
          params: requestParams,
        })
        await queryClient.invalidateQueries({ queryKey: ['pulse', activeSessionId] })
        await queryClient.invalidateQueries({ queryKey: ['pending'] })
      } catch (err) {
        setRestError(err instanceof Error ? err.message : '提交回答失败')
      } finally {
        setDecidingTool(false)
      }
    },
    [
      decidingTool,
      isStreaming,
      answerQuestion,
      activeSessionId,
      state.sessionId,
      selectedModel,
      requestParams,
      queryClient,
    ],
  )

  const handleDecideTool = useCallback(
    async (callId: string, decision: ApprovalDecision) => {
      if (decidingTool || isStreaming) return
      setDecidingTool(true)
      setRestError(null)
      try {
        await decideTool(callId, decision, {
          sessionId: activeSessionId ?? state.sessionId,
          model: selectedModel,
          params: requestParams,
        })
        await queryClient.invalidateQueries({ queryKey: ['pulse', activeSessionId] })
        await queryClient.invalidateQueries({ queryKey: ['pending'] })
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
      requestParams,
      queryClient,
    ],
  )

  // 上下文环：有目录窗口信息时按「最后一次上游调用」的 prompt token 计算
  // （DSH 的 context meter）。窗口先看这份部署声明的 caps.context_window，
  // 再看动态目录——与用量页保持同一套取值顺序。
  const contextWindow = useMemo(() => {
    if (!selectedModel) return null
    for (const deployment of modelsQuery.data?.aliases?.[selectedModel] ?? []) {
      const declared = deployment.caps?.context_window
      if (typeof declared === 'number' && declared > 0) return declared
    }
    for (const vendor of catalogQuery.data?.vendors ?? []) {
      for (const item of vendor.models ?? []) {
        if (item.id === selectedModel || `${vendor.provider}/${item.id}` === selectedModel) {
          return item.context_window ?? null
        }
      }
    }
    // 别名：看它第一个部署
    const deployment = modelsQuery.data?.aliases?.[selectedModel]?.[0]
    if (deployment) {
      for (const vendor of catalogQuery.data?.vendors ?? []) {
        if (vendor.provider !== deployment.provider) continue
        const item = vendor.models.find((model) => model.id === deployment.model)
        if (item) return item.context_window ?? null
      }
    }
    return null
  }, [selectedModel, catalogQuery.data, modelsQuery.data])

  // 没有在途 usage 时（刷新页面 / 上一轮已结束）从用量接口取最近一轮的上下文占用。
  // 消息里带的 usage 是**整轮合计**——工具循环里每圈都重发整段历史，合计可以
  // 远超窗口，拿它算环会显示「1200%」这种假数字（线上真实案例）。
  const usageTurnsQuery = useQuery({
    queryKey: ['usage-turns', activeSessionId],
    queryFn: () => api.usageTurns(activeSessionId ?? ''),
    enabled: Boolean(activeSessionId) && Boolean(contextWindow) && !state.usage,
    retry: false,
  })

  const contextRatio = useMemo(() => {
    if (!contextWindow) return null
    // 在途：这一圈 usage 就是这一刻压进窗口的量。
    if (state.usage) return Math.min(1, (state.usage.input_tokens ?? 0) / contextWindow)
    const items = usageTurnsQuery.data?.items ?? []
    const contextTokens = items.length ? items[items.length - 1].context_input_tokens : null
    if (typeof contextTokens !== 'number' || contextTokens <= 0) return null
    return Math.min(1, contextTokens / contextWindow)
  }, [contextWindow, state.usage, usageTurnsQuery.data])

  const workspaceLabel = useMemo(() => {
    if (!activeSession) return null
    if (activeSession.project_id) {
      return projects.find((item) => item.id === activeSession.project_id)?.name ?? '项目'
    }
    return '普通对话'
  }, [activeSession, projects])

  const activeProject = activeSession?.project_id
    ? projects.find((item) => item.id === activeSession.project_id)
    : undefined
  const title = activeSession?.title || activeProject?.name || 'ZPortico'
  const pendingCount =
    (pendingQuery.data?.approvals.length ?? 0) + (pendingQuery.data?.questions.length ?? 0)
  // 标题栏就是最外层的“通知中心”：后台标签页也能看到还有几项在等你。
  useEffect(() => {
    document.title =
      pendingCount > 0 ? `(${pendingCount}) 待确认 · ${title}` : title
    return () => {
      document.title = 'ZPortico'
    }
  }, [pendingCount, title])
  const notifiedPendingRef = useRef(0)
  useEffect(() => {
    if (pendingCount === 0) {
      notifiedPendingRef.current = 0
      return
    }
    if (pendingCount <= notifiedPendingRef.current) return
    notifiedPendingRef.current = pendingCount
    if (document.visibilityState === 'visible') return
    if (
      typeof window !== 'undefined' &&
      'Notification' in window &&
      Notification.permission === 'granted'
    ) {
      const notice = new Notification('ZPortico：有事项在等你', {
        body: `${pendingCount} 个审批/提问等待处理`,
        tag: 'portico-pending',
      })
      notice.onclick = () => window.focus()
    }
  }, [pendingCount])
  const healthHint = healthQuery.isError
    ? '网关未就绪'
    : healthQuery.data?.status === 'ok'
      ? ''
      : '网关状态未知'
  // 目录里至少有一个厂商配了密钥且能列型号，才算“有模型可用”。
  const modelReady =
    Object.keys(modelsQuery.data?.aliases ?? {}).length > 0 ||
    (catalogQuery.data?.vendors ?? []).some(
      (vendor) => vendor.available && vendor.models.length > 0,
    )
  const runtimeHint =
    catalogQuery.isSuccess && !modelReady
      ? '还没有可用模型：到设置里填一个厂商的 API key'
      : healthHint
  // 没有工作区/仓库的普通对话不显示文件栏（否则默认展开就是一片红字）。
  const panelAvailable = Boolean(activeSession?.workspace || activeSession?.repo)

  // 视口变窄时按「正文至少 CENTER_MIN」重新收窄，拖拽范围也用同一套约束。
  // 收起的那一侧按 0 占位，这样剩下那栏能拖到自己的最大值。
  const panelWidth = clampPanelWidth(
    storedPanelWidth,
    viewportWidth,
    sidebarOpen ? storedSidebarWidth : 0,
  )
  const sidebarWidth = clampSidebarWidth(
    storedSidebarWidth,
    viewportWidth,
    panelOpen ? storedPanelWidth : 0,
  )
  const panelMax = maxPanelWidth(viewportWidth, sidebarOpen ? sidebarWidth : 0)
  const sidebarMax = maxSidebarWidth(viewportWidth, panelOpen ? panelWidth : 0)

  return (
    <div className="ade-app-shell flex w-full overflow-hidden bg-bg text-ink">
      <AutoResumeCard />
      {sidebarOpen && isMobile ? (
        <div className="fixed inset-0 z-40">
          <button
            type="button"
            aria-label="关闭会话列表"
            onClick={() => toggleSidebar()}
            className="absolute inset-0 bg-black/30"
          />
          <div className="ade-drawer ade-safe-top absolute inset-y-0 left-0 w-[86%] max-w-[320px] shadow-pop [&>aside]:w-full [&>aside]:border-r-0">
            <SessionSidebar
              sessions={visibleSessions}
              activeId={activeSessionId}
              loading={sessionsQuery.isLoading}
              onSelect={(id) => {
                handleSelect(id)
                toggleSidebar()
              }}
              projects={projects}
              onCreate={() => {
                void handleCreate()
                toggleSidebar()
              }}
              onCreateProject={() => {
                setProjectDialogOpen(true)
                toggleSidebar()
              }}
              onCreateInProject={(projectId) => {
                void handleCreateInProject(projectId)
                toggleSidebar()
              }}
              onDelete={handleDelete}
              onRename={handleRename}
              onSyncProject={handleSyncProject}
              onEditProjectAgents={(project) => {
                setAgentsProject(project)
                toggleSidebar()
              }}
              onEditProjectSandbox={(project) => {
                setSandboxProject(project)
                toggleSidebar()
              }}
              onEditProjectEnv={(project) => {
                setEnvProject(project)
                toggleSidebar()
              }}
              onEditProjectTokens={(project) => {
                setTokensProject(project)
                toggleSidebar()
              }}
              onOpenSettings={() => {
                setSettingsOpen(true)
                toggleSidebar()
              }}
              workspaceLabel={workspaceLabel}
              graphModels={graphModelsQuery.data?.models ?? []}
              graphModelId={graphModelId}
              onGraphModelChange={setGraphModelId}
              onOpenGraphModels={() => setGraphModelsOpen(true)}
              query={sessionSearch}
              onQueryChange={setSessionSearch}
              hasMore={sessionsQuery.hasNextPage}
              loadingMore={sessionsQuery.isFetchingNextPage}
              onLoadMore={() => void sessionsQuery.fetchNextPage()}
              archiveGroups={archiveGroups}
              archiveLoading={foldersQuery.isLoading || archivedQuery.isLoading}
            />
          </div>
        </div>
      ) : sidebarOpen ? (
        <>
          <SessionSidebar
            width={sidebarWidth}
            sessions={visibleSessions}
            activeId={activeSessionId}
            loading={sessionsQuery.isLoading}
            projects={projects}
            onSelect={handleSelect}
            onCreate={handleCreate}
            onCreateProject={() => setProjectDialogOpen(true)}
            onCreateInProject={(projectId) => void handleCreateInProject(projectId)}
            onDelete={handleDelete}
            onRename={handleRename}
            onSyncProject={handleSyncProject}
            onEditProjectAgents={setAgentsProject}
            onEditProjectSandbox={setSandboxProject}
            onEditProjectEnv={setEnvProject}
            onEditProjectTokens={setTokensProject}
            onOpenSettings={() => setSettingsOpen(true)}
            workspaceLabel={workspaceLabel}
            graphModels={graphModelsQuery.data?.models ?? []}
            graphModelId={graphModelId}
            onGraphModelChange={setGraphModelId}
            onOpenGraphModels={() => setGraphModelsOpen(true)}
            query={sessionSearch}
            onQueryChange={setSessionSearch}
            hasMore={sessionsQuery.hasNextPage}
            loadingMore={sessionsQuery.isFetchingNextPage}
            onLoadMore={() => void sessionsQuery.fetchNextPage()}
            archiveGroups={archiveGroups}
            archiveLoading={foldersQuery.isLoading || archivedQuery.isLoading}
          />
          <ResizeHandle
            label="会话栏"
            side="left"
            value={sidebarWidth}
            min={SIDEBAR_MIN}
            max={sidebarMax}
            onChange={(next) =>
              setSidebarWidth(clampSidebarWidth(next, viewportWidth, panelOpen ? panelWidth : 0))
            }
            onReset={() => setSidebarWidth(SIDEBAR_DEFAULT)}
            testId="sidebar-resizer"
          />
        </>
      ) : null}

      <div className="flex min-w-0 flex-1 flex-col">
        {settingsOpen ? (
          <SettingsPage onClose={() => setSettingsOpen(false)} sessionId={activeSessionId} />
        ) : (
          <>
            <TopBar
              title={title}
              branch={activeSession?.branch}
              worktreeStatus={activeSession?.worktree_status}
              view={view}
              onViewChange={setView}
              sidebarOpen={sidebarOpen}
              onToggleSidebar={toggleSidebar}
              panelOpen={panelOpen}
              onTogglePanel={togglePanel}
              onOpenSettings={() => setSettingsOpen(true)}
              onOpenAuthz={() => setAuthzOpen(true)}
              mobile={isMobile}
              onOpenPanel={() => setPanelDrawerOpen(true)}
              panelAvailable={panelAvailable}
              pendingCenter={
                <PendingCenter
                  pending={pendingQuery.data}
                  onOpenSession={(id) => {
                    setSettingsOpen(false)
                    setActiveSessionId(id)
                  }}
                />
              }
              turnNav={
                view === 'chat' && turns.length > 0 ? (
                  <TurnNav
                    turns={turns}
                    activeTurnId={activeTurnId}
                    onJumpTurn={jumpToTurn}
                    onJumpLatest={jumpToLatest}
                    mobile={isMobile}
                    truncated={
                      (earlierCursor ?? messagesQuery.data?.next_cursor ?? null) !== null
                    }
                  />
                ) : null
              }
            />

            {restError ? (
              <div role="alert" className="border-b border-line bg-surface-2 px-4 py-1.5 text-13 text-bad">
                {restError}
              </div>
            ) : null}
            {notice ? (
              // key=id：同一句提示再次触发也会重新渐显（文案相同但 id 不同）
              <NoticeBar key={notice.id} text={notice.text} onDismiss={() => setNotice(null)} />
            ) : null}
            {contextHealth?.poisoned ? (
              <div
                role="alert"
                className="flex flex-wrap items-center gap-2 border-b border-warn/40 bg-warn/10 px-4 py-2 text-13 text-warn"
              >
                <span>
                  这个会话的上下文已退化（模型在复述动作）。建议先手动重置上下文，或换一个模型；
                  系统不会自动清空历史。
                </span>
                <button
                  type="button"
                  onClick={() => void resetContextNow()}
                  className="rounded border border-warn/50 px-2 py-0.5 text-12 hover:bg-warn/15"
                >
                  重置上下文
                </button>
              </div>
            ) : null}
            <SessionStatusStrip
              status={sessionStatus}
              server={serverStatus}
              goal={goal}
              inbox={inboxItems}
              isStreaming={isStreaming}
              healthHint={runtimeHint}
              onStop={() => void handleStop()}
              onToggleGoal={() => void handleToggleGoal()}
              onContinueGoal={handleContinueGoal}
              onResolvePending={handleResolvePending}
              onSteerInbox={(item) =>
                void api
                  .steerInbox(item.session_id, item.id)
                  .then(() =>
                    queryClient.invalidateQueries({ queryKey: ['pulse', activeSessionId] }),
                  )
                  .catch((err: unknown) =>
                    setRestError(err instanceof Error ? err.message : '插话失败'),
                  )
              }
              onRemoveInbox={(item) =>
                void api
                  .deleteInbox(item.session_id, item.id)
                  .then(() =>
                    queryClient.invalidateQueries({ queryKey: ['pulse', activeSessionId] }),
                  )
                  .catch((err: unknown) =>
                    setRestError(err instanceof Error ? err.message : '移除失败'),
                  )
              }
            />

            <GraphPanel sessionId={activeSessionId} />

            {/* 抽屉/输入条占满剩余高度时，消息区可能被压成 0；必须裁掉它的
                溢出，否则消息列表会盖在抽屉上，把「展开」等按钮的点击吃掉。 */}
            {view === 'chat' ? (
              <div className="@container relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
              <MessageList
                sessionId={activeSessionId}
                messages={messages}
                hasEarlier={(earlierCursor ?? messagesQuery.data?.next_cursor ?? null) !== null}
                loadingEarlier={loadingEarlier}
                onLoadEarlier={() => void handleLoadEarlier()}
                pendingUser={pendingUser}
                stream={state}
                onRetry={handleRegenerate}
                onDecideTool={handleDecideTool}
                onAnswerQuestion={handleAnswerQuestion}
                decidingTool={decidingTool}
                pendingCallIds={pendingCallIds}
                pendingApprovals={pendingApprovals}
                pendingQuestions={pendingQuestions}
                turns={turns}
                serverTurnFiles={turnFilesQuery.data?.items}
                deliverableExtensions={
                  turnFilesQuery.data?.extensions ?? agentSettingsQuery.data?.deliverable_extensions
                }
                activeTurnId={activeTurnId}
                onActiveTurnChange={setActiveTurnId}
                jumpRequest={jumpRequest}
                onJumped={handleJumped}
                onReadingAnchor={handleReadingAnchor}
                onFollowChange={handleFollowChange}
                restoreAnchor={restoreAnchor}
                lastTurnId={turns[turns.length - 1]?.turnId ?? null}
                streaming={isStreaming || sessionStatus.pendingInteraction}
                onRegenerate={handleRegenerate}
                onEdit={handleEditMessage}
                onPickSuggestion={(text) => setDraft(activeSessionId, text)}
                onCreateProject={() => setProjectDialogOpen(true)}
                onOpenSettings={() => setSettingsOpen(true)}
                modelReady={modelReady}
                mobile={isMobile}
              />
              {/* 轮次刻度轨与「回到最新」浮在消息区右侧，不参与列表内部的排布 */}
              {!isMobile ? (
                <TurnRail turns={turns} activeTurnId={activeTurnId} onJumpTurn={jumpToTurn} />
              ) : null}
              {awayFromBottom ? (
                <button
                  type="button"
                  onClick={jumpToLatest}
                  data-testid="back-to-latest"
                  className="absolute bottom-3 left-1/2 z-10 -translate-x-1/2 rounded-full border border-line bg-surface px-3 py-2 text-13 text-ink-2 shadow-[0_2px_10px_rgba(0,0,0,0.12)] transition-colors hover:text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent md:bottom-4"
                >
                  回到最新
                </button>
              ) : null}
              </div>
            ) : view === 'events' ? (
              <TrajectoryView sessionId={activeSessionId} />
            ) : (
              <UsageView sessionId={activeSessionId} model={selectedModel ?? activeSession?.model ?? null} />
            )}

            {/* 输入区只属于「对话」：轨迹与用量是只读账本（设计稿图 2/图 3 的底部
                没有任何底栏）。在那边挂一个能发消息的输入框等于承诺「这里可以
                接着聊」，可这些视图并不显示这一轮的回复。 */}
            {view === 'chat' ? (
              <div className="ade-safe-bottom">
                <TaskTreePanel items={todos} />
                {editingTurn?.sessionId === activeSessionId ? (
                  <div className="flex items-center gap-2 border-t border-line bg-accent-soft px-4 py-1.5 text-12 text-accent-strong">
                    <span className="min-w-0 flex-1 truncate">
                      正在编辑第{' '}
                      {turns.find((turn) => turn.turnId === editingTurn.turnId)?.index ?? '?'} 轮，
                      发送后会替换这一轮
                    </span>
                    <button
                      type="button"
                      onClick={() => setEditingTurn(null)}
                      className="shrink-0 rounded px-1.5 py-0.5 hover:bg-surface"
                    >
                      取消
                    </button>
                  </div>
                ) : null}
                {isMobile ? (
                  <MobilePendingDock
                    approvals={pendingApprovals}
                    questions={pendingQuestions}
                    deciding={decidingTool}
                    onDecide={handleDecideTool}
                    onAnswer={handleAnswerQuestion}
                  />
                ) : null}
                <Composer
                  value={draft}
                  onChange={(value) => setDraft(activeSessionId, value)}
                  onSend={handleSend}
                  onStop={handleStop}
                  streaming={isStreaming}
                  modelControl={
                    <div className="flex min-w-0 flex-1 items-center gap-1.5">
                      <ModelMenu
                        catalog={catalogQuery.data}
                        value={selectedModel}
                        onChange={setSelectedModel}
                      />
                      <EffortMenu
                        options={effortOptions}
                        value={effectiveEffort}
                        onChange={setReasoningEffort}
                      />
                      <button
                        type="button"
                        onClick={() => void handleSetGoal()}
                        disabled={isStreaming}
                        title="把当前输入设为目标，允许自动续行"
                        className="hidden h-8 shrink-0 items-center rounded-full px-2 text-11 text-ink-3 transition-colors hover:bg-surface-2 hover:text-ink disabled:opacity-40 sm:inline-flex"
                      >
                        目标
                      </button>
                    </div>
                  }
                  contextRatio={contextRatio}
                  approvalMode={agentSettingsQuery.data?.approval_mode ?? 'manual'}
                  onChangeApprovalMode={(mode) => void changeApprovalMode(mode)}
                  compact={isMobile}
                  attachments={attachments}
                  onPickFiles={handlePickFiles}
                  onRemoveAttachment={handleRemoveAttachment}
                  onClearAttachments={handleClearAttachments}
                  uploading={uploading}
                  disabled={catalogQuery.isSuccess && !modelReady && !selectedModel}
                />
              </div>
            ) : null}
          </>
        )}
      </div>

      {agentsProject ? (
        <ProjectAgentsDialog project={agentsProject} onClose={() => setAgentsProject(null)} />
      ) : null}

      {sandboxProject ? (
        <ProjectSandboxDialog
          project={sandboxProject}
          onClose={() => setSandboxProject(null)}
          onSaved={() => void projectsQuery.refetch()}
        />
      ) : null}

      {envProject ? <ProjectEnvDialog project={envProject} onClose={() => setEnvProject(null)} /> : null}

      {authzOpen && activeSessionId ? (
        <SessionAuthzDialog
          sessionId={activeSessionId}
          onClose={() => setAuthzOpen(false)}
        />
      ) : null}

      {tokensProject ? (
        <ProjectTokensDialog
          project={tokensProject}
          onClose={() => setTokensProject(null)}
          onSaved={() => void projectsQuery.refetch()}
        />
      ) : null}

      {projectDialogOpen ? (
        <ProjectDialog
          workspaces={workspacesQuery.data}
          onClose={() => setProjectDialogOpen(false)}
          onCreated={(project) => void handleProjectCreated(project)}
        />
      ) : null}

      <GraphModelsDialog open={graphModelsOpen} onClose={() => setGraphModelsOpen(false)} />

      {pendingDelete ? (
        <UndoToast
          text={`会话「${pendingDelete.title}」已删除`}
          onUndo={undoDelete}
          onDismiss={undoDelete}
        />
      ) : null}

      {!settingsOpen && !isMobile && panelOpen && panelAvailable ? (
        <>
          <ResizeHandle
            label="文件栏"
            side="right"
            value={panelWidth}
            min={PANEL_MIN}
            max={panelMax}
            onChange={(next) =>
              setPanelWidth(clampPanelWidth(next, viewportWidth, sidebarOpen ? sidebarWidth : 0))
            }
            onReset={() => setPanelWidth(PANEL_DEFAULT)}
            testId="panel-resizer"
          />
          <RightPanel width={panelWidth} session={activeSession} />
        </>
      ) : null}
      {!settingsOpen && isMobile && panelDrawerOpen && panelAvailable ? (
        <div className="fixed inset-0 z-40">
          <button
            type="button"
            aria-label="关闭文件与 Worktree"
            onClick={() => setPanelDrawerOpen(false)}
            className="absolute inset-0 bg-black/30"
          />
          <div className="ade-drawer [&>aside]:w-full absolute inset-y-0 right-0 w-[86%] max-w-[340px] shadow-pop">
            <RightPanel session={activeSession} />
          </div>
        </div>
      ) : null}
    </div>
  )
}
