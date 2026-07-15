# Hourly Usage Trend Design

## Goal

Change the admin usage dashboard request trend from daily aggregation to hourly aggregation. The chart must remain meaningful when the selected range contains only one active hour.

## Data Contract

The existing `/api/usage/stability` endpoint keeps its filters, summary, model metrics, request details, and pagination unchanged. Each entry in `trend` changes to:

```json
{
  "hour": "2026-07-15T08:00:00Z",
  "total": 12,
  "success_rate": 91.6666666667
}
```

The backend groups stored UTC audit timestamps by UTC hour and returns only hours containing matching requests, ordered chronologically. It does not manufacture success-rate values for empty hours.

## Chart Behavior

The browser parses each UTC `hour` value and formats labels in the browser's local timezone as `MM-DD HH:00`. Horizontal positions are calculated from elapsed time between the first and last returned hours, so gaps between active hours remain proportional.

Request volume and success rate retain their independent vertical scales. Both series render circular markers in addition to polylines. With one hourly bucket, both markers remain visible even though no line segment can be formed.

The chart subtitle identifies the returned local-time span and says `按小时汇总`. Empty results continue to show the existing empty-state message.

## Compatibility

No route parameters or database schema change. Existing summary, model, request-detail, and pagination consumers remain compatible. The frontend reads the new `hour` field instead of the former `date` field.

## Verification

- Backend test: multiple requests within an hour produce one bucket.
- Backend test: requests in separate hours produce separate chronological buckets with correct totals and success rates.
- Frontend check: a single bucket shows both colored markers.
- Frontend check: multiple buckets use local hourly labels and proportional horizontal spacing.
- Regression check: filtering, summary metrics, model performance, request details, and pagination still load.
