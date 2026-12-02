import { describe, expect, it } from 'vitest';
import { isValidSha, piReconcileVisible, piWorkerFailureLabel } from './Graph';

const sha = '0123456789abcdef0123456789abcdef01234567';

describe('piReconcileVisible', () => {
  it('is true only for an operator phase held from submitted with a run id', () => {
    expect(piReconcileVisible({ phase: 'operator', held_from: 'submitted', run_id: 'run-1' })).toBe(true);
  });

  it('is false for other phases, other holds and a missing run id', () => {
    expect(piReconcileVisible({ phase: 'operator', held_from: 'submitted_timeout', run_id: 'run-1' })).toBe(false);
    expect(piReconcileVisible({ phase: 'dispatch', held_from: 'submitted', run_id: 'run-1' })).toBe(false);
    expect(piReconcileVisible({ phase: 'operator', held_from: 'submitted', run_id: null })).toBe(false);
    expect(piReconcileVisible({ phase: 'operator', held_from: 'submitted', run_id: '' })).toBe(false);
  });
});

describe('isValidSha', () => {
  it('accepts a full 40-character lowercase hex sha, ignoring surrounding spaces', () => {
    expect(isValidSha(sha)).toBe(true);
    expect(isValidSha(` ${sha} `)).toBe(true);
  });

  it('rejects wrong lengths and non-hex characters', () => {
    expect(isValidSha(sha.slice(0, 39))).toBe(false);
    expect(isValidSha(`${sha}0`)).toBe(false);
    expect(isValidSha('z123456789abcdef0123456789abcdef01234567')).toBe(false);
    expect(isValidSha(sha.slice(0, 7))).toBe(false);
    expect(isValidSha('')).toBe(false);
  });

  it('accepts uppercase hex because pasted shas are normalized to lowercase', () => {
    expect(isValidSha(sha.toUpperCase())).toBe(true);
  });
});

describe('piWorkerFailureLabel', () => {
  it('maps every known worker failure reason', () => {
    expect(piWorkerFailureLabel('timeout')).toBe('Тайм-аут выполнения');
    expect(piWorkerFailureLabel('provider')).toBe('Сбой провайдера модели');
    expect(piWorkerFailureLabel('aborted')).toBe('Запуск прерван');
    expect(piWorkerFailureLabel('unknown')).toBe('Точная причина неизвестна');
  });

  it('falls back to the unknown wording for missing or empty reasons', () => {
    expect(piWorkerFailureLabel(null)).toBe('Точная причина неизвестна');
    expect(piWorkerFailureLabel(undefined)).toBe('Точная причина неизвестна');
    expect(piWorkerFailureLabel('')).toBe('Точная причина неизвестна');
    expect(piWorkerFailureLabel('  ')).toBe('Точная причина неизвестна');
  });
});
