import { useEffect, useState } from 'react'

import { api } from '../../api/client'
import type { Project, ProjectEnvStatus } from '../../api/types'
import { Button } from '../../components/Button'
import { Modal } from '../../components/Modal'

interface ProjectEnvDialogProps {
  project: Project
  onClose: () => void
}

function formatBytes(value?: number): string {
  const size = value ?? 0
  if (size <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let index = 0
  let current = size
  while (current >= 1024 && index < units.length - 1) {
    current /= 1024
    index += 1
  }
  return `${current >= 10 || index === 0 ? current.toFixed(0) : current.toFixed(1)} ${units[index]}`
}

const MODE_LABEL: Record<string, string> = {
  shared: 'shared（所有会话可写）',
  'read-only': 'read-only（只读复用）',
  off: 'off（未开启）',
}

/**
 * 项目共享环境：只读展示 root/工具链/各步就绪状态/磁盘占用，
 * 「重建」走 `POST /projects/{id}/env/repair`（服务端加锁、新代际、冒烟后切换）。
 */
export function ProjectEnvDialog({ project, onClose }: ProjectEnvDialogProps) {
  const [status, setStatus] = useState<ProjectEnvStatus | null>(null)
  const [loading, setLoading] = useState(true)
  const [building, setBuilding] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const load = async () => {
    setError(null)
    try {
      const data = await api.getProjectEnv(project.id)
      setStatus(data)
    } catch (err) {
      setError(err instanceof Error ? err.message : '读取项目共享环境失败')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    api
      .getProjectEnv(project.id)
      .then((data) => {
        if (!cancelled) setStatus(data)
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : '读取项目共享环境失败')
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [project.id])

  const repair = async () => {
    if (building) return
    setBuilding(true)
    setError(null)
    try {
      const data = await api.repairProjectEnv(project.id, { force: true })
      const failed = data.results?.find((item) => !item.ok)
      if (failed) setError(`${failed.step} 构建失败：${failed.error || '未知错误'}`)
      await load()
    } catch (err) {
      setError(err instanceof Error ? err.message : '重建项目共享环境失败')
    } finally {
      setBuilding(false)
    }
  }

  const steps = status?.steps ?? []
  const readyCount = steps.filter((step) => step.ready).length
  const toolchains = Object.entries(status?.toolchains ?? {}).filter(([, version]) => version)
  const issues = [...(status?.issues ?? []), ...(status?.warnings ?? [])]

  return (
    <Modal
      ariaLabel={`${project.name} 的共享环境`}
      onClose={onClose}
      busy={building}
      overlayClassName="fixed inset-0 z-50 flex items-center justify-center px-4"
      className="relative flex max-h-[86vh] w-full max-w-[640px] flex-col overflow-y-auto rounded-[var(--radius-card)] border border-line bg-surface p-5 shadow-pop"
    >
      <h2 className="text-15 font-semibold text-ink">
        共享环境
        <span className="ml-2 text-13 font-normal text-ink-3">{project.name}</span>
      </h2>
      <p className="mt-1 text-12 leading-relaxed text-ink-3">
        项目内所有会话复用同一份依赖与缓存：`.venv` / `node_modules` 是指向环境区的软链，
        装包由 <code>env_step</code> 加锁完成，不会重建软链。
      </p>

      {loading ? <p className="mt-4 text-13 text-ink-3">读取中…</p> : null}
      {error ? <p className="mt-3 text-13 text-bad">{error}</p> : null}

      {status ? (
        <div className="mt-4 space-y-3">
          <div className="grid grid-cols-[88px_1fr] gap-x-3 gap-y-2 text-13">
            <span className="text-ink-3">模式</span>
            <span className="text-ink">{MODE_LABEL[status.mode] ?? status.mode}</span>
            <span className="text-ink-3">目录</span>
            <code className="break-all rounded bg-surface-2 px-1.5 py-0.5 font-mono text-12 text-ink-2">
              {status.root || '（未配置）'}
            </code>
            <span className="text-ink-3">工具链</span>
            <span className="text-ink-2">
              {toolchains.length
                ? toolchains.map(([name, version]) => `${name} ${version}`).join(' · ')
                : '按宿主 PATH 解析'}
            </span>
            <span className="text-ink-3">占用</span>
            <span className="tnum text-ink-2">
              {formatBytes(status.disk_bytes)}
              {status.quota_bytes ? ` / ${formatBytes(status.quota_bytes)}` : ''}
            </span>
          </div>

          <section>
            <div className="flex items-baseline justify-between gap-2">
              <h3 className="text-13 font-medium text-ink">依赖步骤</h3>
              <span className="tnum text-12 text-ink-3">
                {readyCount}/{steps.length} 就绪
              </span>
            </div>
            {steps.length ? (
              <ul className="mt-1.5 space-y-1">
                {steps.map((step) => (
                  <li
                    key={step.name}
                    className="flex items-center justify-between gap-2 rounded-[var(--radius-control)] border border-line px-2.5 py-1.5 text-13"
                  >
                    <span className="font-mono text-12 text-ink-2">{step.name}</span>
                    <span className="flex items-center gap-2">
                      {step.generation ? (
                        <span className="tnum text-12 text-ink-3">{step.generation}</span>
                      ) : null}
                      <span
                        className={`rounded-full px-2 py-0.5 text-11 font-medium ${
                          step.ready ? 'bg-ok-soft text-ok' : 'bg-warn-soft text-warn'
                        }`}
                      >
                        {step.ready ? '就绪' : '待构建'}
                      </span>
                    </span>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="mt-1 text-12 text-ink-3">
                清单里没有声明依赖步骤（空仓库或已由项目自行管理）。
              </p>
            )}
          </section>

          {issues.length ? (
            <section>
              <h3 className="text-13 font-medium text-ink">需要留意</h3>
              <ul className="mt-1 space-y-1">
                {issues.map((item) => (
                  <li key={item} className="text-12 leading-relaxed text-warn">
                    · {item}
                  </li>
                ))}
              </ul>
            </section>
          ) : null}
        </div>
      ) : null}

      <div className="mt-4 flex items-center justify-between gap-2">
        <Button variant="ghost" size="sm" disabled={loading || building} onClick={() => void load()}>
          刷新
        </Button>
        <div className="flex items-center gap-2">
          <Button variant="ghost" size="sm" onClick={onClose}>
            关闭
          </Button>
          <Button
            variant="primary"
            size="sm"
            disabled={loading || building || !status?.enabled}
            onClick={() => void repair()}
            title={status?.enabled ? '按清单重建环境（新代际，冒烟后切换）' : '共享环境未开启'}
          >
            {building ? '构建中…' : '重建环境'}
          </Button>
        </div>
      </div>
    </Modal>
  )
}
