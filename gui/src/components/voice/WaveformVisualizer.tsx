import React, { useRef, useEffect } from 'react'
import type { VoiceState } from './VoiceToggle'

export interface WaveformVisualizerProps {
  state: VoiceState
  width?: number
  height?: number
}

const BAR_COUNT = 32
const BAR_GAP = 2

function drawRoundedBar(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  w: number,
  h: number,
): void {
  const r = Math.min(w / 2, 3)
  ctx.beginPath()
  ctx.moveTo(x + r, y)
  ctx.lineTo(x + w - r, y)
  ctx.arcTo(x + w, y, x + w, y + r, r)
  ctx.lineTo(x + w, y + h - r)
  ctx.arcTo(x + w, y + h, x + w - r, y + h, r)
  ctx.lineTo(x + r, y + h)
  ctx.arcTo(x, y + h, x, y + h - r, r)
  ctx.lineTo(x, y + r)
  ctx.arcTo(x, y, x + r, y, r)
  ctx.closePath()
  ctx.fill()
}

export const WaveformVisualizer: React.FC<WaveformVisualizerProps> = ({
  state,
  width = 300,
  height = 80,
}) => {
  const canvasRef = useRef<HTMLCanvasElement>(null)

  useEffect(() => {
    const canvas = canvasRef.current
    if (!canvas) return
    const ctx = canvas.getContext('2d')
    if (!ctx) return

    const barW = (width - BAR_GAP * (BAR_COUNT - 1)) / BAR_COUNT
    const cy = height / 2
    const speaking = state === 'speaking'
    const listening = state === 'listening' || state === 'followup_listening'

    if (!speaking && !listening) {
      ctx.clearRect(0, 0, width, height)
      ctx.strokeStyle = 'rgba(148,163,184,0.15)'
      ctx.lineWidth = 1.5
      ctx.beginPath()
      ctx.moveTo(0, cy)
      ctx.lineTo(width, cy)
      ctx.stroke()
      return
    }

    // Animate the reported voice state without opening a second microphone stream.
    const color = speaking ? '#22c55e' : '#ef4444'
    const speed = speaking ? 2.8 : 3
    const base = speaking ? 0.25 : 0.15
    const range = speaking ? 0.75 : 0.35
    const heightScale = speaking ? 0.7 : 0.65
    let frame = 0
    let startTs: number | null = null
    const draw = (ts: number): void => {
      startTs ??= ts
      const elapsed = (ts - startTs) / 1000
      ctx.clearRect(0, 0, width, height)
      ctx.fillStyle = color
      for (let i = 0; i < BAR_COUNT; i++) {
        const phase = (i / BAR_COUNT) * Math.PI * 4
        const amp = base + range * Math.abs(Math.sin(elapsed * speed + phase))
        const barH = Math.max(4, amp * height * heightScale)
        drawRoundedBar(ctx, i * (barW + BAR_GAP), cy - barH / 2, barW, barH)
      }
      frame = requestAnimationFrame(draw)
    }
    frame = requestAnimationFrame(draw)
    return () => cancelAnimationFrame(frame)
  }, [state, width, height])

  return (
    <canvas
      ref={canvasRef}
      width={width}
      height={height}
      className="rounded-lg"
      role="img"
      aria-label="Voice activity indicator"
    />
  )
}

export default WaveformVisualizer
