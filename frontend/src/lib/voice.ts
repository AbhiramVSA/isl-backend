import { distressPhrases } from '$lib/distressPhrases';
import type { AudioAnalysis, DistressLevel, PipelineConfig } from '$lib/types';

export const distressLabel: Record<DistressLevel, string> = { critical: 'Critical', elevated: 'Elevated', low: 'Low', none: 'None' };
export const distressClass: Record<DistressLevel, string> = { critical: 'critical', elevated: 'high', low: 'normal', none: 'off' };

export type Thresholds = Pick<PipelineConfig, 'audio_scream_threshold' | 'audio_fear_threshold' | 'audio_distress_threshold'>;
/** The backend's defaults, for pages that do not load the live settings. */
export const defaultThresholds: Thresholds = { audio_scream_threshold: 0.2, audio_fear_threshold: 0.5, audio_distress_threshold: 0.55 };

export function asLevel(value: string | null | undefined): DistressLevel {
  return value === 'critical' || value === 'elevated' || value === 'low' ? value : 'none';
}
export const isFlagged = (analysis: Pick<AudioAnalysis, 'distress'> | undefined) => Object.values(analysis?.distress ?? {}).some(Boolean);
/** Clips scored before the service sent a level fall back to their flags, as the backend does. */
export const levelOf = (analysis: AudioAnalysis): DistressLevel => asLevel(analysis.distress_level || (isFlagged(analysis) ? 'elevated' : 'none'));

export const pct = (value: number | null | undefined) => `${Math.round((value ?? 0) * 100)}%`;
export function durationLabel(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return '—';
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return ms < 60_000 ? `${(ms / 1000).toFixed(1)} s` : `${(ms / 60_000).toFixed(1)} min`;
}
export const capitalize = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);

// Same folding as _normalize() in the recognition service: no apostrophes, nukta or zero-width
// joiners, and chandrabindu written as anusvara.
const fold = (word: string) => word.toLowerCase().normalize('NFC').replace(/['’‘`़​-‍﻿]/g, '').replace(/ँ/g, 'ं');
const WORD = /[\p{L}\p{N}_ऀ-ॣ०-ॿఀ-౿'’‘`​-‍﻿]+/gu;

/** Splits a transcript into plain and matched parts. Keywords are English names ("help") while the
    caller may have said "बचाओ", so every phrase behind a keyword is looked up. */
export function markKeywords(text: string, keywords: string[]): { text: string; hit: boolean }[] {
  const words = [...text.matchAll(WORD)].map((m) => ({ start: m.index, end: m.index + m[0].length, word: fold(m[0]) })).filter((w) => w.word);
  const phrases = keywords.flatMap((key) => distressPhrases[key] ?? [key]).map((phrase) => phrase.split(/\s+/).map(fold));
  const parts: { text: string; hit: boolean }[] = [];
  let done = 0;
  for (let i = 0; i < words.length; ) {
    const length = Math.max(0, ...phrases.filter((p) => p.every((word, k) => words[i + k]?.word === word)).map((p) => p.length));
    if (!length) { i += 1; continue; }
    const start = words[i].start; const end = words[i + length - 1].end;
    if (start > done) parts.push({ text: text.slice(done, start), hit: false });
    parts.push({ text: text.slice(start, end), hit: true });
    done = end; i += length;
  }
  if (done < text.length) parts.push({ text: text.slice(done), hit: false });
  return parts;
}
