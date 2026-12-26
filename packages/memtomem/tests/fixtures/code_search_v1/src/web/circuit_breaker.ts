// Synthetic TypeScript declarations for JS/TS ChunkType classification tests.

export interface RetryPolicyShape {
  readonly maxAttempts: number;
  readonly backoffMs: number;
}

export enum CircuitState {
  Closed = "closed",
  Open = "open",
}

export class AdaptiveCircuitBreaker {
  private state: CircuitState = CircuitState.Closed;

  public currentState(): CircuitState {
    return this.state;
  }
}

export const computeBackoffDelay = (attempt: number): number => {
  return Math.min(1000 * attempt, 5000);
};

export const MAX_BREAKER_WINDOW = 60;
