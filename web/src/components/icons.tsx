/** 图标统一走 lucide（ISC，currentColor，1.5px 描边）；保留旧导出名，调用点不用改。 */
import {
  ChevronDown,
  Menu,
  Plus,
  RotateCw,
  Send,
  Square,
  Trash2,
} from 'lucide-react'

interface IconProps {
  className?: string
}

export function SendIcon({ className = 'h-4 w-4' }: IconProps) {
  return <Send className={className} strokeWidth={1.5} aria-hidden="true" />
}

export function StopIcon({ className = 'h-4 w-4' }: IconProps) {
  return <Square className={className} strokeWidth={1.5} aria-hidden="true" />
}

export function PlusIcon({ className = 'h-4 w-4' }: IconProps) {
  return <Plus className={className} strokeWidth={1.5} aria-hidden="true" />
}

export function TrashIcon({ className = 'h-4 w-4' }: IconProps) {
  return <Trash2 className={className} strokeWidth={1.5} aria-hidden="true" />
}

export function MenuIcon({ className = 'h-4 w-4' }: IconProps) {
  return <Menu className={className} strokeWidth={1.5} aria-hidden="true" />
}

export function ChevronIcon({ className = 'h-4 w-4' }: IconProps) {
  return <ChevronDown className={className} strokeWidth={1.5} aria-hidden="true" />
}

export function RefreshIcon({ className = 'h-4 w-4' }: IconProps) {
  return <RotateCw className={className} strokeWidth={1.5} aria-hidden="true" />
}
