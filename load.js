import http from 'k6/http';
import exec from 'k6/execution';
import { check, sleep } from 'k6';

export const options = {
  scenarios: {
    fleet: {
      executor: 'shared-iterations',
      vus: 10,
      iterations: 1000,
      maxDuration: '30s',
      gracefulStop: '30s',
    },
  },
  thresholds: {
    checks: ['rate==1'],
    http_req_failed: ['rate==0'],
    iterations: ['count==1000'],
  },
};

export default function () {
  const index = exec.scenario.iterationInTest;
  const emergency = index === 999;
  const event = {
    type: emergency ? 'Emergency' : 'Position',
    vehicle_plate: 'ABC-' + String(index % 100).padStart(3, '0'),
    coordinates: { latitude: '3.450000', longitude: '-76.530000' },
    status: 'OK',
  };

  const sentAt = new Date().toISOString();
  const response = http.post(
    __ENV.ENDPOINT || 'http://127.0.0.1:8082/prod/event-notification',
    JSON.stringify(event),
    { headers: { 'Content-Type': 'application/json' } },
  );
  const eventId = response.status === 200 ? response.json('event_id') : null;
  const hasEventId =
    Number.isInteger(eventId) ||
    (typeof eventId === 'string' && eventId.length > 0);
  console.log(
    `request_sent_at ${sentAt} index=${index} type=${event.type} event_id=${eventId}`,
  );
  check(response, {
    'is status 200': r => r.status === 200,
    'event saved': r => r.status === 200 && hasEventId,
  });
  sleep(0.1);
}
