import type { JarvisProfile } from "@/lib/jarvisApi";

export const jarvisFixture: JarvisProfile = {
  session_id: "jarvis-session",
  host_id: "ubuntu",
  workspace: "/home/user/jarvis",
  model: "claude-fable-5-1",
  paused: false,
  council: [
    { role: "product", model: "claude-opus-5[1m]" },
    { role: "technical", model: "gpt-5.6-sol" },
    { role: "delivery", model: "grok-4.6" },
  ],
  memory: [
    { id: "m1", text: "Протокол проекта остаётся обычным диалогом.", created_at: 1788880000 },
  ],
  projects: [
    {
      session_id: "focus-project",
      title: "Focus Sprint",
      workspace: "/home/user/focus",
      host_id: "ubuntu",
      phase: "ready",
    },
  ],
  events: [
    {
      id: "event-1",
      project_session_id: "focus-project",
      kind: "incident",
      summary: "Нужна проверка результата браузера",
      status: "uncertain",
      created_at: 1788880300,
      attempts: 1,
    },
  ],
};
