// Only live runs need polling. Interrupted runs remain inactive until restarted.
const activeStudioStatuses = new Set([
  "queued", "launched", "allocating_gpu", "uploading_dataset", "running_training",
  "downloading_adapter", "downloading_artifacts", "exporting_model", "running",
]);

export function isActiveStudioStatus(status: string): boolean {
  return activeStudioStatuses.has(status.toLowerCase());
}
