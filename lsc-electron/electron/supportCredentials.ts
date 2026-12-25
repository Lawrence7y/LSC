/**
 * 主进程私密反馈凭证存储：token 只在主进程持有，落盘前用 safeStorage（Windows DPAPI）加密；
 * 加密不可用时仅在内存保留（不写明文），任何渲染进程 API 都不会返回 token。
 */

import fs from 'fs'
import path from 'path'
import type { FeedbackKind } from './supportValidation'

export interface CredentialCrypto {
  encrypt(plain: string): string
  decrypt(cipher: string): string
}

export interface StoredFeedbackEntry {
  id: string
  token: string
  kind: FeedbackKind
  summary: string
  status: string
  createdAt: string
  reply?: string
  fixedVersion?: string
  updatedAt?: string
}

export interface PublicFeedbackItem {
  id: string
  kind: FeedbackKind
  summary: string
  status: string
  createdAt: string
  reply?: string
  fixedVersion?: string
  updatedAt?: string
}

interface DiskEntry {
  id: string
  tokenEnc: string
  kind: FeedbackKind
  summary: string
  status: string
  createdAt: string
  reply?: string
  fixedVersion?: string
  updatedAt?: string
}

const MAX_ENTRIES = 50
const KINDS: readonly FeedbackKind[] = ['bug', 'suggestion', 'other']

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isKind(value: unknown): value is FeedbackKind {
  return typeof value === 'string' && (KINDS as readonly string[]).includes(value)
}

function optionalString(value: unknown, maxLength: number): string | undefined {
  if (typeof value !== 'string') return undefined
  const trimmed = value.trim()
  if (!trimmed) return undefined
  return trimmed.slice(0, maxLength)
}

export function toPublicFeedback(entry: StoredFeedbackEntry): PublicFeedbackItem {
  const item: PublicFeedbackItem = {
    id: entry.id,
    kind: entry.kind,
    summary: entry.summary,
    status: entry.status,
    createdAt: entry.createdAt,
  }
  if (entry.reply) item.reply = entry.reply
  if (entry.fixedVersion) item.fixedVersion = entry.fixedVersion
  if (entry.updatedAt) item.updatedAt = entry.updatedAt
  return item
}

export function publicFeedbackList(entries: StoredFeedbackEntry[]): PublicFeedbackItem[] {
  return [...entries]
    .sort((a, b) => (a.createdAt < b.createdAt ? 1 : a.createdAt > b.createdAt ? -1 : 0))
    .map(toPublicFeedback)
}

/** 从磁盘加载凭证记录；解密失败的条目直接跳过（不抛错、不泄露路径/密文）。 */
export function loadCredentialEntries(
  filePath: string,
  crypto: CredentialCrypto | null,
): StoredFeedbackEntry[] {
  if (!crypto) return []
  let raw: string
  try {
    raw = fs.readFileSync(filePath, 'utf8')
  } catch {
    return []
  }
  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch {
    return []
  }
  if (!isRecord(parsed) || !Array.isArray(parsed.entries)) return []
  const entries: StoredFeedbackEntry[] = []
  for (const item of parsed.entries) {
    if (!isRecord(item)) continue
    if (typeof item.id !== 'string' || typeof item.tokenEnc !== 'string') continue
    if (!isKind(item.kind)) continue
    if (typeof item.summary !== 'string' || typeof item.status !== 'string') continue
    if (typeof item.createdAt !== 'string') continue
    let token: string
    try {
      token = crypto.decrypt(item.tokenEnc)
    } catch {
      continue
    }
    if (!token) continue
    const entry: StoredFeedbackEntry = {
      id: item.id,
      token,
      kind: item.kind,
      summary: item.summary.slice(0, 200),
      status: item.status.slice(0, 32),
      createdAt: item.createdAt,
    }
    const reply = optionalString(item.reply, 2000)
    const fixedVersion = optionalString(item.fixedVersion, 64)
    const updatedAt = optionalString(item.updatedAt, 64)
    if (reply !== undefined) entry.reply = reply
    if (fixedVersion !== undefined) entry.fixedVersion = fixedVersion
    if (updatedAt !== undefined) entry.updatedAt = updatedAt
    entries.push(entry)
    if (entries.length >= MAX_ENTRIES) break
  }
  return entries
}

let tmpCounter = 0

/**
 * 加密保存凭证记录；无加密能力时拒绝落盘（返回 false，调用方保留内存副本）。
 * 写入采用临时文件 + 原子替换；任何失败都不会删除或改动之前的凭证文件。
 */
export function saveCredentialEntries(
  filePath: string,
  entries: StoredFeedbackEntry[],
  crypto: CredentialCrypto | null,
): boolean {
  if (!crypto) return false
  tmpCounter += 1
  const tmpPath = `${filePath}.${process.pid}.${Date.now()}.${tmpCounter}.tmp`
  let renamed = false
  try {
    const diskEntries: DiskEntry[] = entries.slice(0, MAX_ENTRIES).map((entry) => {
      const disk: DiskEntry = {
        id: entry.id,
        tokenEnc: crypto.encrypt(entry.token),
        kind: entry.kind,
        summary: entry.summary,
        status: entry.status,
        createdAt: entry.createdAt,
      }
      if (entry.reply) disk.reply = entry.reply
      if (entry.fixedVersion) disk.fixedVersion = entry.fixedVersion
      if (entry.updatedAt) disk.updatedAt = entry.updatedAt
      return disk
    })
    const payload = JSON.stringify({ version: 1, entries: diskEntries }, null, 2)
    const dir = path.dirname(filePath)
    fs.mkdirSync(dir, { recursive: true })
    fs.writeFileSync(tmpPath, payload, { encoding: 'utf8', mode: 0o600 })
    fs.renameSync(tmpPath, filePath)
    renamed = true
    return true
  } catch {
    // 保留之前的凭证文件，仅清理本次临时文件
    return false
  } finally {
    if (!renamed) {
      try {
        fs.unlinkSync(tmpPath)
      } catch {
        // 临时文件不存在或清理失败均不影响旧凭证文件
      }
    }
  }
}
