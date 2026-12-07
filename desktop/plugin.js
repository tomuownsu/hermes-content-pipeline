// Content Pipeline — calendar of scheduled Instagram + LinkedIn posts with a mandatory approval gate.
// Plain ESM (no JSX). Backend: dashboard/plugin_api.py. Agent tools: content_* (see __init__.py).
import {
  host, useValue, useQuery, useQueryClient, Button, Input, Textarea, SegmentedControl, EmptyState, ErrorState,
  Skeleton, ConfirmDialog, Badge, profileColorSoft, cn,
  ROUTES_AREA, SIDEBAR_NAV_AREA, PALETTE_AREA
} from '@hermes/plugin-sdk'
import { useState, useMemo, useEffect } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'content-pipeline'
const VERSION = 'v0.7'
// Windows puts the window controls top-right, over our header actions: push the header down.
const IS_WINDOWS = typeof navigator !== 'undefined' &&
  /win/i.test((navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || navigator.userAgent || '')
const PATH = '/content'
const DAY = 86400000
const WEEKDAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']

const PLATFORM = {
  instagram: { label: 'Instagram', short: 'IG', color: 'hsl(330 70% 60%)', limit: 2200 },
  linkedin: { label: 'LinkedIn', short: 'in', color: 'hsl(210 75% 58%)', limit: 3000 },
  tiktok: { label: 'TikTok', short: 'TT', color: 'hsl(177 65% 42%)', limit: 2200 }
}
const ACCOUNTS = { personal: 'Personal · yurikorolevonline', business: 'Business · @quantivizedsystems' }
const TRIALS = { '': 'Normal reel (followers + non-followers)', manual: 'Trial, graduate by hand', auto: 'Trial, auto-graduate if it performs' }
const VARIANTS = ['hookA', 'hookB', 'hookC', 'winner-feed', 'zoom-speed-trial', 'rerun-feed']
const VARIANT_COLOR = { hookA: 'hsl(200 75% 55%)', hookB: 'hsl(30 85% 55%)', hookC: 'hsl(140 55% 45%)' }
const STATUS = {
  draft: { label: 'Draft', glyph: '○' },
  pending_approval: { label: 'Needs approval', glyph: '◐' },
  approved: { label: 'Approved', glyph: '●' },
  publishing: { label: 'Publishing', glyph: '↻' },
  rejected: { label: 'Rejected', glyph: '✕' },
  published: { label: 'Published', glyph: '✓' },
  failed: { label: 'Failed', glyph: '!' },
  cancelled: { label: 'Cancelled', glyph: '–' }
}

// ---------- date helpers (local time) ----------
const startOfDay = d => new Date(d.getFullYear(), d.getMonth(), d.getDate())
const addDays = (d, n) => new Date(d.getFullYear(), d.getMonth(), d.getDate() + n)
const mondayOf = d => addDays(startOfDay(d), -((d.getDay() + 6) % 7))
const dayKey = d => `${d.getFullYear()}-${d.getMonth() + 1}-${d.getDate()}`
const hhmm = d => d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
const pad = n => String(n).padStart(2, '0')
const toInput = iso => {
  if (!iso) return ''
  const d = new Date(iso)
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`
}
const fromInput = v => (v ? new Date(v).toISOString() : null)
const fmt = iso => (iso ? new Date(iso).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : 'Not scheduled')

function monthRange(anchor) {
  const first = new Date(anchor.getFullYear(), anchor.getMonth(), 1)
  const s = mondayOf(first)
  const last = new Date(anchor.getFullYear(), anchor.getMonth() + 1, 0)
  return { start: s, days: Math.ceil(((last - s) / DAY + 1) / 7) * 7 }
}


// ---------- media previews ----------
const isUrl = s => /^https?:\/\//i.test(s)
const isVideoName = s => /\.(mp4|mov|webm|m4v)(\?|$)/i.test(s)

function useMedia(ctx, src, w = 640) {
  const connection = useValue(host.state.connectionId) || 'local'
  return useQuery({
    queryKey: [ID, connection, 'media', src, w], enabled: !isUrl(src), staleTime: Infinity, retry: false,
    queryFn: () => ctx.rest(`/media?w=${w}&path=${encodeURIComponent(src)}`)
  })
}

function Thumb({ ctx, src, size, fit = 'cover' }) {
  const q = useMedia(ctx, src, 96)
  const box = { width: size, height: size, flex: 'none', borderRadius: 4, overflow: 'hidden', background: 'var(--chrome-action-hover)',
    display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 10, color: 'var(--ui-text-tertiary)' }
  let url = null, label = null
  if (isUrl(src)) { if (isVideoName(src)) label = '▶'; else url = src }
  else if (q.isPending) label = '…'
  else if (q.isError) label = '?'
  else if (q.data?.kind === 'video') label = '▶'
  else if (q.data?.data_url) url = q.data.data_url
  else label = 'big'
  return jsx('div', { style: box, title: src, children: url
    ? jsx('img', { src: url, alt: '', style: { width: '100%', height: '100%', objectFit: fit } })
    : label })
}

// Looks like the post will on the platform; multiple media act as a carousel.
function PostPreview({ ctx, platform, caption, media }) {
  const plat = PLATFORM[platform]
  const [idx, setIdx] = useState(0)
  const n = media.length
  const cur = Math.min(idx, Math.max(0, n - 1))
  const go = d => setIdx((cur + d + n) % n)
  const arrow = (side, d, glyph) => jsx('button', {
    type: 'button', title: d < 0 ? 'Previous' : 'Next', onClick: () => go(d),
    style: { position: 'absolute', top: '50%', [side]: 6, transform: 'translateY(-50%)', width: 26, height: 26, borderRadius: '50%',
      border: 'none', cursor: 'pointer', background: 'rgba(0,0,0,0.55)', color: 'white', fontSize: 16, lineHeight: '26px', padding: 0 },
    children: glyph
  })
  const text = platform === 'linkedin'
    ? (caption.length > 280 ? caption.slice(0, 280) + '… see more' : (caption || '(empty caption)'))
    : (caption.length > 125 ? caption.slice(0, 125) + '… more' : (caption || '(empty caption)'))
  const textEl = jsx('div', { style: { padding: platform === 'linkedin' ? '0 10px 8px' : '8px 10px', fontSize: 13, whiteSpace: 'pre-wrap', wordBreak: 'break-word' }, children: text })
  return jsxs('div', { style: { border: '1px solid var(--ui-stroke-secondary)', borderRadius: 8, overflow: 'hidden' }, children: [
    jsxs('div', { style: { display: 'flex', alignItems: 'center', gap: 8, padding: '8px 10px' }, children: [
      jsx('div', { style: { width: 28, height: 28, borderRadius: '50%', background: plat.color, flex: 'none' } }),
      jsxs('div', { style: { fontSize: 12, lineHeight: 1.2 }, children: [
        jsx('div', { style: { fontWeight: 600 }, children: 'Quantivized Systems' }),
        jsx('div', { style: { color: 'var(--ui-text-tertiary)' }, children: plat.label })
      ] })
    ] }),
    platform === 'linkedin' && textEl,
    n > 0 && jsxs('div', { style: { position: 'relative', display: 'flex', justifyContent: 'center', background: 'var(--chrome-action-hover)' }, children: [
      jsx(BigMedia, { ctx, src: media[cur] }, media[cur]),
      n > 1 && arrow('left', -1, '‹'),
      n > 1 && arrow('right', 1, '›'),
      n > 1 && jsx('div', { style: { position: 'absolute', top: 8, right: 8, padding: '1px 8px', borderRadius: 10, fontSize: 11, background: 'rgba(0,0,0,0.55)', color: 'white' }, children: `${cur + 1}/${n}` })
    ] }),
    n > 1 && jsx('div', { style: { display: 'flex', justifyContent: 'center', gap: 5, padding: '8px 0 2px' },
      children: media.map((m, i) => jsx('button', { type: 'button', title: `Slide ${i + 1}`, onClick: () => setIdx(i),
        style: { width: 6, height: 6, borderRadius: '50%', border: 'none', padding: 0, cursor: 'pointer',
          background: i === cur ? plat.color : 'var(--ui-text-quaternary)' } }, i)) }),
    n > 1 && jsx('div', { style: { display: 'flex', gap: 6, padding: 8, overflowX: 'auto' },
      children: media.map((m, i) => jsx('button', { type: 'button', title: `Slide ${i + 1}`, onClick: () => setIdx(i),
        style: { padding: 0, border: i === cur ? `2px solid ${plat.color}` : '2px solid transparent', borderRadius: 6, cursor: 'pointer',
          background: 'none', opacity: i === cur ? 1 : 0.6, flex: 'none' },
        children: jsx(Thumb, { ctx, src: m, size: 52 }) }, i)) }),
    platform !== 'linkedin' && textEl
  ] })
}

function BigMedia({ ctx, src }) {
  const q = useMedia(ctx, src)
  const url = isUrl(src) ? (isVideoName(src) ? null : src) : q.data?.data_url
  if (url) return jsx('img', { src: url, alt: '', style: { maxWidth: '100%', maxHeight: 320, objectFit: 'contain' } })
  if (q.isError && !isUrl(src)) return jsx('div', { style: { padding: 24, fontSize: 12, color: 'var(--ui-text-tertiary)' }, children: `Preview failed: ${String(q.error?.message || q.error).slice(0, 120)}` })
  const note = q.isPending && !isUrl(src) ? 'Loading preview…' : (isVideoName(src) || q.data?.kind === 'video') ? `▶ video: ${src.split('/').pop()}` : q.data?.too_large ? 'Image too large to preview' : "Can't preview this file"
  return jsx('div', { style: { padding: 24, fontSize: 12, color: 'var(--ui-text-tertiary)' }, children: note })
}

// ---------- calendar ----------
function PostChip({ ctx, post, selected, onSelect }) {
  const plat = PLATFORM[post.platform] || PLATFORM.linkedin
  const st = STATUS[post.status] || STATUS.draft
  const dim = post.status === 'cancelled' || post.status === 'published'
  return jsxs('button', {
    type: 'button',
    title: `${plat.label} · ${st.label}\n${post.caption.slice(0, 200)}`,
    onClick: e => { e.stopPropagation(); onSelect(post.id) },
    className: cn(
      'flex w-full items-center gap-1 truncate rounded px-1.5 py-0.5 text-left text-[0.6875rem] leading-4 border-l-2 hover:brightness-110',
      post.status === 'draft' && 'border-dashed',
      post.status === 'pending_approval' && 'ring-1 ring-(--ui-accent)',
      dim && 'opacity-55', post.status === 'cancelled' && 'line-through',
      selected && 'outline outline-1 outline-(--ui-accent)'
    ),
    style: { background: profileColorSoft(plat.color, 20), borderLeftColor: plat.color },
    children: [
      post.media?.[0] && jsx(Thumb, { ctx, src: post.media[0], size: 18 }),
      jsx('span', { className: 'shrink-0 font-semibold', children: plat.short }),
      jsx('span', { className: 'shrink-0 tabular-nums text-(--ui-text-tertiary)', children: post.scheduled_at ? hhmm(new Date(post.scheduled_at)) : '' }),
      jsx('span', { className: 'shrink-0', children: st.glyph }),
      jsx('span', { className: 'truncate', children: post.caption.split('\n')[0] || '(empty)' })
    ]
  })
}

function DayCell({ ctx, date, inMonth, posts, selectedId, onSelect, onAdd }) {
  const today = dayKey(date) === dayKey(new Date())
  return jsxs('div', {
    className: cn('group flex min-h-0 flex-col gap-0.5 border-b border-r border-(--ui-stroke-secondary) p-1', !inMonth && 'opacity-55'),
    children: [
      jsxs('div', { className: 'mb-0.5 flex items-center justify-between', children: [
        jsx('span', {
          className: cn('rounded-full px-1.5 text-[0.6875rem] tabular-nums', today ? 'bg-(--ui-accent) font-semibold text-(--ui-accent-foreground,white)' : 'text-(--ui-text-secondary)'),
          children: date.getDate()
        }),
        jsx('button', {
          type: 'button', title: 'New post on this day', onClick: () => onAdd(date),
          className: 'rounded px-1 text-xs text-(--ui-text-tertiary) opacity-0 hover:bg-(--chrome-action-hover) hover:text-foreground group-hover:opacity-100',
          children: '+'
        })
      ] }),
      ...posts.map(p => jsx(PostChip, { ctx, post: p, selected: selectedId === p.id, onSelect }, p.id))
    ]
  })
}

function Grid({ ctx, range, anchor, byDay, selectedId, onSelect, onAdd }) {
  const cells = []
  for (let i = 0; i < range.days; i++) {
    const d = addDays(range.start, i)
    cells.push(jsx(DayCell, {
      ctx, date: d, inMonth: d.getMonth() === anchor.getMonth(), posts: byDay.get(dayKey(d)) || [], selectedId, onSelect, onAdd
    }, i))
  }
  return jsxs('div', { style: { display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0 }, children: [
    jsx('div', { className: 'border-b border-(--ui-stroke-secondary) text-[0.6875rem] text-(--ui-text-tertiary)', style: { display:'grid',gridTemplateColumns:'repeat(7, minmax(0, 1fr))' },
      children: WEEKDAYS.map(w => jsx('div', { className: 'px-2 py-1', children: w }, w)) }),
    jsx('div', {
      className: 'min-h-0 flex-1 overflow-auto border-l border-t border-(--ui-stroke-secondary)',
      style: { display:'grid',gridTemplateColumns:'repeat(7, minmax(0, 1fr))', gridTemplateRows: `repeat(${range.days / 7}, minmax(7rem, 1fr))` },
      children: cells
    })
  ] })
}

// ---------- editor ----------
function Label({ children }) {
  return jsx('div', { className: 'mb-1 text-[0.6875rem] uppercase tracking-wide text-(--ui-text-quaternary)', children })
}

const SELECT_CLS = 'h-8 w-full rounded-md border border-(--ui-stroke-secondary) bg-transparent px-2 text-sm'

function Editor({ ctx, post, rest, onClose, onChanged }) {
  const [f, setF] = useState(() => ({
    platform: post.platform, caption: post.caption, media: post.media.join('\n'),
    when: toInput(post.scheduled_at), notes: post.notes, account: post.account || '',
    trial: post.trial || '', variant: post.variant || '', reel_id: post.reel_id || ''
  }))
  const [base, setBase] = useState(post.updated_at)
  const [busy, setBusy] = useState(false)
  const [rejecting, setRejecting] = useState(false)
  const [reason, setReason] = useState('')
  const [del, setDel] = useState(false)

  const server = { platform: post.platform, caption: post.caption, media: post.media.join('\n'), when: toInput(post.scheduled_at), notes: post.notes, account: post.account || '', trial: post.trial || '', variant: post.variant || '', reel_id: post.reel_id || '' }
  const dirty = JSON.stringify(f) !== JSON.stringify({ ...server })
  const stale = post.updated_at !== base

  useEffect(() => { // pick up edits Hermes made while there are no unsaved changes
    if (stale && !dirty) { setF({ ...server }); setBase(post.updated_at) }
  })

  const set = k => v => setF(prev => ({ ...prev, [k]: v }))
  const plat = PLATFORM[f.platform]
  const over = f.caption.length > plat.limit
  const contentChanged = f.platform !== server.platform || f.caption !== server.caption || f.media !== server.media || f.when !== server.when || f.account !== server.account || f.trial !== server.trial
  const locksApproval = contentChanged && (post.status === 'approved' || post.status === 'pending_approval')

  const call = async (path, method = 'POST', body, ok) => {
    setBusy(true)
    try {
      const res = await rest(path, { method, body })
      if (ok) host.notify({ kind: 'success', message: ok })
      onChanged()
      return res
    } catch (e) {
      host.notifyError(e, 'Request failed')
      return null
    } finally { setBusy(false) }
  }
  const payload = () => ({
    platform: f.platform, caption: f.caption, notes: f.notes,
    account: f.platform === 'instagram' ? (f.account || null) : null,
    trial: f.platform === 'instagram' ? (f.trial || 'off') : 'off',
    variant: f.variant || null, reel_id: f.reel_id.trim() || null,
    media: f.media.split('\n').map(s => s.trim()).filter(Boolean),
    scheduled_at: fromInput(f.when)
  })
  const save = async () => {
    const body = post.status === 'published' ? { variant: f.variant || null, reel_id: f.reel_id.trim() || null } : payload()
    const res = await call(`/posts/${post.id}`, 'PATCH', body, locksApproval ? 'Saved — approval was reset' : 'Saved')
    if (res) { setBase(res.post.updated_at) }
    return res
  }
  const saveThen = async path => { if (dirty) { const r = await save(); if (!r) return } await call(path, 'POST', undefined, path.endsWith('submit') ? 'Submitted for approval' : undefined) }

  const discuss = async () => {
    const text = [
      `Let's work on this ${plat.label} post (content pipeline id: ${post.id}, status: ${post.status}, scheduled: ${fmt(post.scheduled_at)}).`,
      '', 'Current caption:', '"""', post.caption, '"""', '',
      'Use the content_get / content_update tools to apply edits. You cannot approve posts; I approve in the Content Pipeline page.',
      '', 'What I want to change: '
    ].join('\n')
    try {
      await host.newChat()
      const ok = await host.composer.setDraft(null, text)
      if (!ok) throw new Error('composer not ready')
      host.navigate('/')
    } catch (e) {
      await window.navigator.clipboard?.writeText?.(text)
      host.notify({ kind: 'info', message: 'Could not prefill chat — context copied to clipboard' })
    }
  }

  const st = STATUS[post.status]
  const editable = !['published', 'cancelled', 'publishing'].includes(post.status)

  return jsxs('aside', { className: 'flex shrink-0 flex-col gap-3 overflow-auto border-l border-(--ui-stroke-secondary) p-4', style: { width: '26rem' }, children: [
    jsxs('div', { className: 'flex items-center justify-between gap-2', children: [
      jsxs('div', { className: 'flex items-center gap-2', children: [
        jsx(Badge, { children: `${st.glyph} ${st.label}` }),
        jsx('span', { className: 'text-xs text-(--ui-text-quaternary)', children: post.id })
      ] }),
      jsx(Button, { type: 'button', variant: 'ghost', size: 'sm', onClick: onClose, children: '✕' })
    ] }),

    stale && dirty && jsxs('div', { className: 'rounded border border-(--ui-accent) p-2 text-xs', children: [
      'This post was changed elsewhere (Hermes?). ',
      jsx('button', { type: 'button', className: 'underline', onClick: () => { setF({ ...server }); setBase(post.updated_at) }, children: 'Discard mine and reload' })
    ] }),
    post.status === 'approved' && !post.approval_valid && jsx('div', { className: 'rounded border border-(--ui-accent) p-2 text-xs', children: 'Content changed since approval — it will not post until approved again.' }),
    post.status === 'rejected' && post.rejected_reason && jsx('div', { className: 'rounded border border-(--ui-stroke-secondary) p-2 text-xs', children: `Rejected: ${post.rejected_reason}` }),
    post.status === 'failed' && post.error && jsx('div', { className: 'rounded border border-(--ui-stroke-secondary) p-2 text-xs', children: `Publish failed: ${post.error}` }),

    jsxs('div', { className: 'gap-2', style: { display: 'grid', gridTemplateColumns: '1fr 1fr' }, children: [
      jsxs('div', { children: [jsx(Label, { children: 'Platform' }),
        jsx('select', { className: SELECT_CLS, value: f.platform, disabled: !editable, onChange: e => set('platform')(e.target.value),
          children: Object.entries(PLATFORM).map(([k, v]) => jsx('option', { value: k, children: v.label }, k)) })] }),
      jsxs('div', { children: [jsx(Label, { children: 'Posts at' }),
        jsx(Input, { type: 'datetime-local', value: f.when, disabled: !editable, onChange: e => set('when')(e.target.value) })] })
    ] }),
    f.platform === 'instagram' && jsxs('div', { children: [jsx(Label, { children: 'Instagram account (required)' }),
      jsxs('select', { className: SELECT_CLS, value: f.account, disabled: !editable, onChange: e => set('account')(e.target.value), children: [
        jsx('option', { value: '', children: 'Choose an account…' }, ''),
        ...Object.entries(ACCOUNTS).map(([k, v]) => jsx('option', { value: k, children: v }, k))
      ] })] }),
    f.platform === 'instagram' && jsxs('div', { children: [jsx(Label, { children: 'Reel audience' }),
      jsx('select', { className: SELECT_CLS, value: f.trial, disabled: !editable, onChange: e => set('trial')(e.target.value),
        children: Object.entries(TRIALS).map(([k, v]) => jsx('option', { value: k, children: v }, k)) })] }),
    f.platform === 'instagram' && jsxs('div', { className: 'gap-2', style: { display: 'grid', gridTemplateColumns: '1fr 1fr' }, children: [
      jsxs('div', { children: [jsx(Label, { children: 'Variant' }),
        jsxs('select', { className: SELECT_CLS, value: f.variant, disabled: post.status === 'cancelled', onChange: e => set('variant')(e.target.value), children: [
          jsx('option', { value: '', children: '—' }, ''), ...VARIANTS.map(v => jsx('option', { value: v, children: v }, v))] })] }),
      jsxs('div', { children: [jsx(Label, { children: 'Reel id (groups variants)' }),
        jsx(Input, { value: f.reel_id, disabled: post.status === 'cancelled', placeholder: 'e.g. 2026-12-portals', onChange: e => set('reel_id')(e.target.value) })] })
    ] }),

    jsxs('div', { children: [
      jsxs('div', { className: 'flex items-center justify-between', children: [jsx(Label, { children: 'Caption' }),
        jsx('span', { className: cn('mb-1 text-[0.6875rem] tabular-nums', over ? 'font-semibold text-(--ui-accent)' : 'text-(--ui-text-quaternary)'), children: `${f.caption.length}/${plat.limit}` })] }),
      jsx(Textarea, { rows: 12, value: f.caption, disabled: !editable, onChange: e => set('caption')(e.target.value) })
    ] }),
    jsxs('div', { children: [jsx(Label, { children: 'Preview' }), jsx(PostPreview, { ctx, platform: f.platform, caption: f.caption, media: f.media.split('\n').map(s => s.trim()).filter(Boolean) })] }),
    jsxs('div', { children: [jsx(Label, { children: f.platform === 'instagram' ? 'Media (required; one path/URL per line)' : 'Media (optional; one path/URL per line)' }),
      jsx(Textarea, { rows: 2, value: f.media, disabled: !editable, onChange: e => set('media')(e.target.value) })] }),
    jsxs('div', { children: [jsx(Label, { children: 'Internal notes (never posted)' }),
      jsx(Textarea, { rows: 2, value: f.notes, disabled: !editable, onChange: e => set('notes')(e.target.value) })] }),

    locksApproval && jsx('div', { className: 'text-xs text-(--ui-text-tertiary)', children: 'Saving these changes resets approval; you will need to approve again.' }),

    jsxs('div', { className: 'flex flex-wrap gap-2', children: [
      (editable || post.status === 'published') && jsx(Button, { type: 'button', variant: 'outline', disabled: busy || !dirty || over, onClick: save, children: 'Save' }),
      ['draft', 'rejected', 'failed'].includes(post.status) && jsx(Button, { type: 'button', disabled: busy || over, onClick: () => saveThen(`/posts/${post.id}/submit`), children: 'Submit for approval' }),
      jsx(Button, { type: 'button', variant: 'outline', onClick: discuss, children: 'Discuss with Hermes' })
    ] }),

    post.status === 'pending_approval' && jsxs('div', { className: 'space-y-2 rounded border border-(--ui-accent) p-3', children: [
      jsx('div', { className: 'text-sm font-medium', children: 'Waiting for your approval' }),
      jsx('div', { className: 'text-xs text-(--ui-text-tertiary)', children: `Approving locks exactly this text${post.media.length ? ' and media' : ''} for ${fmt(post.scheduled_at)}${post.platform === 'instagram' ? ` on ${post.account ? ACCOUNTS[post.account] : 'NO ACCOUNT (it will not publish)'}${post.trial ? `, as a ${post.trial === 'auto' ? 'trial reel that auto-graduates' : 'trial reel (graduate by hand)'}` : ''}` : ''}.` }),
      dirty
        ? jsx('div', { className: 'text-xs', children: 'Save your edits first; approval applies to the saved version.' })
        : !rejecting
          ? jsxs('div', { className: 'flex gap-2', children: [
              jsx(Button, { type: 'button', disabled: busy, onClick: () => call(`/posts/${post.id}/approve`, 'POST', undefined, 'Approved'), children: 'Approve' }),
              jsx(Button, { type: 'button', variant: 'outline', onClick: () => setRejecting(true), children: 'Reject…' })
            ] })
          : jsxs('div', { className: 'space-y-2', children: [
              jsx(Input, { placeholder: 'What should change?', value: reason, onChange: e => setReason(e.target.value) }),
              jsxs('div', { className: 'flex gap-2', children: [
                jsx(Button, { type: 'button', disabled: busy, onClick: async () => { await call(`/posts/${post.id}/reject`, 'POST', { reason }, 'Rejected'); setRejecting(false); setReason('') }, children: 'Send back' }),
                jsx(Button, { type: 'button', variant: 'ghost', onClick: () => setRejecting(false), children: 'Cancel' })
              ] })
            ] })
    ] }),

    post.status === 'approved' && jsxs('div', { className: 'space-y-2 rounded border border-(--ui-stroke-secondary) p-3', children: [
      jsx('div', { className: 'text-sm', children: `Approved ${fmt(post.approved_at)}. Posts ${fmt(post.scheduled_at)}.` }),
      jsx(Button, { type: 'button', variant: 'outline', disabled: busy, onClick: () => call(`/posts/${post.id}/unapprove`, 'POST', undefined, 'Approval revoked'), children: 'Revoke approval' })
    ] }),
    post.status === 'publishing' && jsx('div', { className: 'rounded border border-(--ui-accent) p-2 text-xs', children: 'Publishing now. If this sticks, a run was interrupted: check Instagram before doing anything, then mark it published or cancel it.' }),
    post.status === 'published' && post.external_url && jsx(Button, { type: 'button', variant: 'outline', onClick: () => window.open(post.external_url), children: 'Open live post' }),

    post.events?.length > 0 && jsxs('div', { children: [jsx(Label, { children: 'History' }),
      jsx('ul', { className: 'space-y-1 text-xs text-(--ui-text-tertiary)', children: post.events.slice(0, 12).map((e, i) =>
        jsx('li', { children: `${new Date(e.ts).toLocaleString([], { dateStyle: 'short', timeStyle: 'short' })} · ${e.actor} ${e.kind}${e.detail ? ` — ${e.detail}` : ''}` }, i)) })] }),

    jsxs('div', { className: 'mt-auto flex gap-2 pt-2', children: [
      post.status !== 'published' && post.status !== 'cancelled' && jsx(Button, { type: 'button', variant: 'ghost', disabled: busy, onClick: () => call(`/posts/${post.id}/cancel`, 'POST', undefined, 'Cancelled'), children: 'Cancel post' }),
      jsx(Button, { type: 'button', variant: 'ghost', disabled: busy, onClick: () => setDel(true), children: 'Delete' })
    ] }),
    jsx(ConfirmDialog, {
      open: del, onClose: () => setDel(false), destructive: true, title: 'Delete this post?',
      description: 'Removes it and its history permanently.', confirmLabel: 'Delete',
      onConfirm: async () => { await rest(`/posts/${post.id}`, { method: 'DELETE' }); onChanged(); onClose() }
    })
  ] })
}


// ---------- reels: hook comparison ----------
const secs = ms => (typeof ms === 'number' ? `${(ms / 1000).toFixed(1)}s` : '—')
const num = n => (typeof n === 'number' ? n.toLocaleString() : '—')

// Small multi-series line chart (plain SVG). series: [{ label, color, points: [{ t: Date, v: number }] }]
function LineChart({ title, series, fmtV }) {
  const W = 320, H = 120, P = { l: 36, r: 8, t: 8, b: 18 }
  const pts = series.flatMap(s => s.points)
  if (pts.length === 0) return jsxs('div', { className: 'text-xs text-(--ui-text-quaternary)', children: [title, ': no snapshots yet'] })
  const t0 = Math.min(...pts.map(p => +p.t)), t1 = Math.max(...pts.map(p => +p.t))
  const vmax = Math.max(1e-9, ...pts.map(p => p.v))
  const x = t => P.l + (t1 === t0 ? (W - P.l - P.r) / 2 : ((+t - t0) / (t1 - t0)) * (W - P.l - P.r))
  const y = v => H - P.b - (v / vmax) * (H - P.t - P.b)
  return jsxs('div', { children: [
    jsx('div', { className: 'mb-1 text-[0.6875rem] uppercase tracking-wide text-(--ui-text-quaternary)', children: title }),
    jsxs('svg', { width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': title, children: [
      jsx('line', { x1: P.l, y1: H - P.b, x2: W - P.r, y2: H - P.b, stroke: 'currentColor', strokeOpacity: 0.2 }),
      jsx('text', { x: 2, y: P.t + 8, fontSize: 9, fill: 'currentColor', opacity: 0.6, children: fmtV(vmax) }),
      jsx('text', { x: 2, y: H - P.b, fontSize: 9, fill: 'currentColor', opacity: 0.6, children: fmtV(0) }),
      jsx('text', { x: P.l, y: H - 4, fontSize: 9, fill: 'currentColor', opacity: 0.6, children: new Date(t0).toLocaleDateString([], { month: 'short', day: 'numeric' }) }),
      t1 !== t0 && jsx('text', { x: W - P.r, y: H - 4, fontSize: 9, textAnchor: 'end', fill: 'currentColor', opacity: 0.6, children: new Date(t1).toLocaleDateString([], { month: 'short', day: 'numeric' }) }),
      ...series.map(s => jsxs('g', { children: [
        jsx('polyline', { fill: 'none', stroke: s.color, strokeWidth: 2, points: s.points.map(p => `${x(p.t)},${y(p.v)}`).join(' ') }),
        ...s.points.map((p, i) => jsx('circle', { cx: x(p.t), cy: y(p.v), r: 2.5, fill: s.color, children: jsx('title', { children: `${s.label}: ${fmtV(p.v)} · ${new Date(p.t).toLocaleString()}` }) }, i))
      ] }, s.label))
    ] }),
    jsx('div', { className: 'flex gap-3 text-[0.6875rem]', children: series.map(s => jsxs('span', { className: 'flex items-center gap-1', children: [
      jsx('span', { style: { width: 8, height: 8, borderRadius: 4, background: s.color, display: 'inline-block' } }), s.label] }, s.label)) })
  ] })
}

function ReelCard({ reel }) {
  const sc = reel.score
  const hooks = reel.variants.filter(v => VARIANT_COLOR[v.variant])
  const seriesOf = key => hooks.map(v => ({ label: v.variant, color: VARIANT_COLOR[v.variant],
    points: v.history.filter(h => typeof h[key] === 'number').map(h => ({ t: new Date(h.at), v: h[key] })) }))
  const th = 'px-2 py-1 text-left text-[0.6875rem] font-normal uppercase tracking-wide text-(--ui-text-quaternary)'
  const td = 'px-2 py-1 tabular-nums'
  return jsxs('div', { className: 'space-y-3 rounded border border-(--ui-stroke-secondary) p-3', children: [
    jsxs('div', { className: 'flex flex-wrap items-baseline gap-2', children: [
      jsx('div', { className: 'text-sm font-semibold', children: reel.reel_id }),
      jsx(Badge, { children: sc.winner ? `★ ${sc.verdict}` : sc.verdict })
    ] }),
    jsx('table', { className: 'w-full text-sm', children: [
      jsx('thead', { children: jsxs('tr', { children: ['Variant', 'Views', 'Avg watch', 'Comments', 'Reach', 'Shares', 'Score', 'Status'].map(h => jsx('th', { className: th, children: h }, h)) }) }, 'h'),
      jsx('tbody', { children: reel.variants.map(v => {
        const m = v.latest || {}
        const win = sc.winner && sc.winner === v.variant
        return jsxs('tr', { className: cn('border-t border-(--ui-stroke-secondary)', win && 'font-semibold'), children: [
          jsx('td', { className: 'px-2 py-1', children: jsxs('span', { className: 'flex items-center gap-1', children: [
            VARIANT_COLOR[v.variant] && jsx('span', { style: { width: 8, height: 8, borderRadius: 4, background: VARIANT_COLOR[v.variant], display: 'inline-block' } }),
            v.variant || '—', v.trial ? jsx('span', { className: 'text-[0.625rem] text-(--ui-text-quaternary)', children: ' trial' }) : null, win ? ' ★' : null] }) }),
          jsx('td', { className: td, children: num(m.views) }),
          jsx('td', { className: td, children: secs(m.ig_reels_avg_watch_time) }),
          jsx('td', { className: td, children: num(m.comments) }),
          jsx('td', { className: td, children: num(m.reach) }),
          jsx('td', { className: td, children: num(m.shares) }),
          jsx('td', { className: td, children: v.variant in sc.scores ? sc.scores[v.variant].toFixed(2) : '—' }),
          jsx('td', { className: 'px-2 py-1 text-xs', children: v.url ? jsx('a', { href: v.url, target: '_blank', rel: 'noopener', className: 'underline', children: v.status }) : v.status })
        ] }, v.post_id)
      }) }, 'b')
    ] }),
    jsxs('div', { style: { display: 'flex', flexWrap: 'wrap', gap: 16 }, children: [
      jsx(LineChart, { title: 'Views over time', series: seriesOf('views'), fmtV: v => Math.round(v).toLocaleString() }),
      jsx(LineChart, { title: 'Avg watch time over time', series: seriesOf('avg_watch'), fmtV: v => `${(v / 1000).toFixed(1)}s` })
    ] })
  ] })
}

function ReelsView({ ctx }) {
  const connection = useValue(host.state.connectionId) || 'local'
  const q = useQuery({ queryKey: [ID, connection, 'reels'], queryFn: () => ctx.rest('/reels'), refetchInterval: 60000, retry: false })
  if (q.isPending) return jsx(Skeleton, { className: 'm-4 h-96' })
  if (q.isError) return jsx('div', { className: 'p-6', children: jsx(ErrorState, { title: 'Could not load reels', description: String(q.error?.message || q.error) }) })
  const reels = q.data.reels || []
  const w = q.data.weights || {}
  return jsxs('div', { className: 'space-y-3 overflow-auto p-4', style: { height: '100%' }, children: [
    jsx('div', { className: 'text-xs text-(--ui-text-tertiary)', children:
      `Winner score: each metric divided by the best hook's, weighted views ×${w.views ?? 1}, avg watch ×${w.avg_watch ?? 1}, comments ×${w.comments ?? 1}; a winner needs a ${Math.round((q.data.lead ?? 0.3) * 100)}% lead over the runner-up. Instagram's API has no retention curve (only average/total watch time and skip rate), so the charts show snapshots over time.` }),
    reels.length === 0
      ? jsx(EmptyState, { title: 'No reels yet', description: 'Give Instagram posts a reel id and a variant (hookA/B/C) to compare them here.' })
      : reels.map(r => jsx(ReelCard, { reel: r }, r.reel_id))
  ] })
}

// ---------- page ----------
function Page({ ctx }) {
  const qc = useQueryClient()
  const [anchor, setAnchor] = useState(() => startOfDay(new Date()))
  const [platform, setPlatform] = useState('all')
  const [onlyPending, setOnlyPending] = useState(false)
  const [selected, setSelected] = useState(null)
  const [view, setView] = useState('calendar')
  const connection = useValue(host.state.connectionId) || 'local'

  const range = useMemo(() => monthRange(anchor), [anchor])
  const startISO = range.start.toISOString()
  const endISO = addDays(range.start, range.days).toISOString()
  const key = [ID, connection]

  const list = useQuery({
    queryKey: [...key, 'list', startISO, endISO],
    queryFn: () => ctx.rest(`/posts?start=${encodeURIComponent(startISO)}&end=${encodeURIComponent(endISO)}`),
    refetchInterval: 15000, retry: false
  })
  const detail = useQuery({
    queryKey: [...key, 'post', selected], enabled: !!selected, retry: false, refetchInterval: 15000,
    queryFn: () => ctx.rest(`/posts/${selected}`)
  })
  const pendingAll = useQuery({
    queryKey: [...key, 'pending'], queryFn: () => ctx.rest('/posts?status=pending_approval'), refetchInterval: 15000, retry: false
  })
  const refresh = () => qc.invalidateQueries({ queryKey: key })

  useEffect(() => ctx.onEvent?.('plugin.content-pipeline.changed', refresh) ?? host.onEvent('plugin.content-pipeline.changed', refresh), [])

  const posts = (list.data?.posts || []).filter(p => (platform === 'all' || p.platform === platform) && (!onlyPending || p.status === 'pending_approval'))
  const scheduled = posts.filter(p => p.scheduled_at)
  const unscheduled = posts.filter(p => !p.scheduled_at)
  const byDay = useMemo(() => {
    const m = new Map()
    for (const p of scheduled) { const k = dayKey(new Date(p.scheduled_at)); if (!m.has(k)) m.set(k, []); m.get(k).push(p) }
    return m
  }, [list.data, platform, onlyPending])
  const pendingCount = pendingAll.data?.posts?.length || 0

  const add = async date => {
    try {
      const at = new Date(date.getFullYear(), date.getMonth(), date.getDate(), 9, 0)
      const res = await ctx.rest('/posts', { method: 'POST', body: { platform: platform === 'all' ? 'linkedin' : platform, caption: '', scheduled_at: at.toISOString() } })
      refresh(); setSelected(res.post.id)
    } catch (e) { host.notifyError(e, 'Could not create post') }
  }

  let body
  if (list.isPending) body = jsx(Skeleton, { className: 'm-4 h-96' })
  else if (list.isError) body = jsx('div', { className: 'p-6', children: jsx(ErrorState, {
    title: 'Content Pipeline backend unavailable',
    description: 'Enable the plugin on the connected server: hermes plugins enable content-pipeline, then restart the gateway.',
    children: jsx(Button, { type: 'button', variant: 'outline', onClick: () => list.refetch(), children: 'Retry' }) }) })
  else body = jsx(Grid, { ctx, range, anchor, byDay, selectedId: selected, onSelect: setSelected, onAdd: add })
  if (view === 'reels') body = jsx(ReelsView, { ctx })

  const shift = n => setAnchor(a => new Date(a.getFullYear(), a.getMonth() + n, 1))

  return jsxs('div', { style: { display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0 }, children: [
    jsxs('div', { style: { display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8, ...(IS_WINDOWS ? { paddingTop: 40 } : {}) }, className: 'border-b border-(--ui-stroke-secondary) px-4 py-2', children: [
      jsx('div', { className: 'mr-2 text-base font-semibold', children: 'Content Pipeline' }),
      jsx('span', { className: 'text-[0.625rem] text-(--ui-text-quaternary)', children: VERSION }),
      jsx(SegmentedControl, { value: view, onChange: setView, sizing: 'content', options: [{ id: 'calendar', label: 'Calendar' }, { id: 'reels', label: 'Reels' }] }),
      ...(view === 'calendar' ? [
        jsx(Button, { type: 'button', variant: 'outline', size: 'sm', onClick: () => shift(-1), children: '‹' }, 'prev'),
        jsx(Button, { type: 'button', variant: 'outline', size: 'sm', onClick: () => setAnchor(startOfDay(new Date())), children: 'Today' }, 'today'),
        jsx(Button, { type: 'button', variant: 'outline', size: 'sm', onClick: () => shift(1), children: '›' }, 'next'),
        jsx('div', { className: 'min-w-36 text-sm font-medium', children: anchor.toLocaleDateString([], { month: 'long', year: 'numeric' }) }, 'month'),
        jsx(SegmentedControl, { value: platform, onChange: setPlatform, sizing: 'content',
          options: [{ id: 'all', label: 'All' }, { id: 'instagram', label: 'Instagram' }, { id: 'linkedin', label: 'LinkedIn' }, { id: 'tiktok', label: 'TikTok' }] }, 'plat')
      ] : []),
      jsx('div', { className: 'ml-auto flex items-center gap-2', children: [
        pendingCount > 0 && jsx(Button, { key: 'p', type: 'button', variant: onlyPending ? 'default' : 'outline', size: 'sm', onClick: () => setOnlyPending(v => !v), children: `${pendingCount} awaiting approval` })
      ] })
    ] }),
    jsx('div', { className: 'border-b border-(--ui-stroke-secondary) px-4 py-2', children: jsx(Button, { key: 'n', type: 'button', size: 'sm', onClick: () => add(new Date(Date.now() + DAY)), children: '+ New post' }) }),
    jsxs('div', { style: { display: 'flex', flex: 1, minHeight: 0 }, children: [
      jsxs('div', { style: { display: 'flex', flexDirection: 'column', flex: 1, minHeight: 0, minWidth: 0 }, children: [
        unscheduled.length > 0 && jsxs('div', { style: { display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 6 }, className: 'border-b border-(--ui-stroke-secondary) px-4 py-1.5', children: [
          jsx('span', { className: 'text-[0.6875rem] uppercase tracking-wide text-(--ui-text-quaternary)', children: 'Unscheduled' }),
          ...unscheduled.map(p => jsx('div', { style: { width: '14rem' }, children: jsx(PostChip, { ctx, post: p, selected: selected === p.id, onSelect: setSelected }) }, p.id))
        ] }),
        jsx('div', { style: { flex: 1, minHeight: 0 }, children: body })
      ] }),
      selected && detail.data?.post && jsx(Editor, { key: selected, ctx, post: detail.data.post, rest: ctx.rest, onClose: () => setSelected(null), onChanged: refresh }),
      selected && detail.isError && jsx('aside', { className: 'w-80 border-l border-(--ui-stroke-secondary) p-4 text-sm', children: 'Post not found.' })
    ] })
  ] })
}

export default {
  id: ID,
  name: 'Content Pipeline',
  register(ctx) {
    ctx.registerMany([
      { id: 'page', area: ROUTES_AREA, data: { path: PATH }, render: () => jsx(Page, { ctx }) },
      { id: 'nav', area: SIDEBAR_NAV_AREA, data: { path: PATH, label: 'Content', codicon: 'megaphone' } },
      { id: 'open', area: PALETTE_AREA, data: { id: 'content-pipeline.open', label: 'Open Content Pipeline', keywords: ['content', 'instagram', 'linkedin', 'posts', 'approve'], run: () => host.navigate(PATH) } }
    ])
  }
}
