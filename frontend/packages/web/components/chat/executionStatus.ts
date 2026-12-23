import type { ExecutionTask } from '@cubeplex/core'

export function executionStatus(task: ExecutionTask) {
  return task.wait_kind === 'tool_jobs' ? 'toolWait' : task.status
}
