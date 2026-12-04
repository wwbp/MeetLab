export type ConciergeRoom = {
  name: string;
  sid?: string;
  metadata?: string;
  numParticipants?: number;
  activeRecording?: boolean;
  creationTime?: string;
};

export type ConciergeTrack = {
  sid: string;
  name?: string;
  source?: string;
  kind?: string;
  muted?: boolean;
  mimeType?: string;
  width?: number;
  height?: number;
};

export type ConciergeParticipant = {
  identity: string;
  sid?: string;
  name?: string;
  state?: string;
  metadata?: string;
  joinedAt?: string;
  isPublisher?: boolean;
  tracks: ConciergeTrack[];
};

export type EventSeverity = 'info' | 'warning' | 'error';

export type ConciergeEvent = {
  id: string;
  /** Which part of the pipeline emitted it. 'runner'/'bot' rows are mirrored logs. */
  source: 'concierge' | 'webhook' | 'runner' | 'bot';
  event: string;
  severity: EventSeverity;
  receivedAt: string;
  roomName?: string;
  participantIdentity?: string;
  payload?: unknown;
};

export type ConciergeInviteDetails = {
  roomName: string;
  meetJoinUrl: string;
  shareText: string;
};

type ConciergeBot = {
  identity: string;
  name?: string;
  state?: string;
  joinedAt?: string;
  trackCount: number;
};

export type ConciergeBotRequest = {
  id: string;
  roomName: string;
  status: 'started' | 'failed';
  requestedAt: string;
  agentName?: string;
  botIdentity?: string;
  runnerSessionId?: string;
  error?: string;
};

export type RoomsResponse = {
  rooms: ConciergeRoom[];
};




export type InviteResponse = {
  invite: ConciergeInviteDetails;
};



export type MediaFileRecord = {
  id: string;
  conv_id: string;
  type: 'recording' | 'transcript' | 'audio_clip' | 'audio_track';
  status: 'pending' | 'available' | 'failed';
  path: string | null;
  created_at: string;
  meta: Record<string, unknown>;
};

// What the runner's session_checks.py found for one meeting (docs/study-support.md, "Session checks").
export type SessionChecks = {
  bot_dropped: 'dropped' | 'dropped_replaced' | 'replacement' | 'never_started' | null;
  few_turns: boolean;
  human_turns: number;
  bot_turns: number;
  min_human_turns: number;
};

export type ConversationRecord = {
  id: string;
  room_name: string;
  bot_identity: string | null;
  started_at: string;
  ended_at: string | null;
  status: 'running' | 'completed' | 'error';
  utterance_count: number;
  checks?: SessionChecks; // absent from a runner older than the checks
  media_files: MediaFileRecord[];
};

export type ConversationsResponse = {
  conversations: ConversationRecord[];
  total: number;
  limit: number;
  offset: number;
};

export type ConciergeRoomHealthStatus = 'missing' | 'idle' | 'active';

export type ConciergeBotHealthStatus = 'missing' | 'starting' | 'connected_no_tracks' | 'connected';
export type ConciergeBotSubscriptionSignalStatus = 'unknown' | 'not_observed' | 'observed';

export type RoomHealthResponse = {
  roomName: string;
  checkedAt: string;
  overallStatus: 'ok' | 'degraded' | 'down';
  room: {
    status: ConciergeRoomHealthStatus;
    exists: boolean;
    numParticipants: number;
    metadata?: string;
    creationTime?: string;
  };
  bot: {
    status: ConciergeBotHealthStatus;
    assignedIdentity?: string;
    /** When the room's session began (the runner's started_at): how long a bot has been joining. */
    startedAt?: string;
    identity?: string;
    state?: string;
    trackCount: number;
    subscriptionSignal: {
      status: ConciergeBotSubscriptionSignalStatus;
      observedAt?: string;
      trackSid?: string;
      sourceEvent?: string;
    };
  };
};
