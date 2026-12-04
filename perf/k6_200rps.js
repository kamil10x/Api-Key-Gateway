import http from "k6/http";
import { check } from "k6";

const BASE_URL = __ENV.BASE_URL || "http://host.docker.internal:8080";
const TARGET_PATH = __ENV.TARGET_PATH || "/v1/quote";
const API_KEY = __ENV.API_KEY || "";
const RATE = Number(__ENV.RATE || 200);
const WARMUP = __ENV.WARMUP || "10s";
const DURATION = __ENV.DURATION || "60s";

export const options = {
  scenarios: {
    warmup: {
      executor: "constant-arrival-rate",
      rate: RATE,
      timeUnit: "1s",
      duration: WARMUP,
      preAllocatedVUs: 50,
      maxVUs: 200,
      tags: { phase: "warmup" },
    },
    measure: {
      executor: "constant-arrival-rate",
      startTime: WARMUP,
      rate: RATE,
      timeUnit: "1s",
      duration: DURATION,
      preAllocatedVUs: 50,
      maxVUs: 200,
      tags: { phase: "measure" },
    },
  },
  thresholds: {
    "http_req_failed{phase:measure}": ["rate<0.01"],
  },
};

export default function () {
  const headers = API_KEY ? { Authorization: `Bearer ${API_KEY}` } : {};
  const res = http.get(`${BASE_URL}${TARGET_PATH}`, { headers });
  check(res, { "status is 200": (r) => r.status === 200 });
}