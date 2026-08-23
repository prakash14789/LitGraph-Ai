import { create } from "zustand";
import { persist } from "zustand/middleware";

import { apiErrorMessage } from "@/lib/utils";
import { litgraphApi } from "@/services/api";
import type { Citation, RetrievalStats, RetrievedSubgraph } from "@/types";

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  citations?: Citation[];
  retrievalStats?: RetrievalStats;
  retrievedSubgraph?: RetrievedSubgraph; // FE-004/FE-005: context panel + entity modal
  warning?: string | null; // POLISH-006 — faithfulness self-audit warning, if any
}

export interface Chat {
  id: string;
  folderKey: string; // threadKey(collectionId) at creation time — which folder this chat belongs to
  title: string; // derived from the first user message, truncated
  messages: ChatMessage[];
  createdAt: number;
  updatedAt: number;
}

// "Folder-wise chat": a folder (Collection) is a retrieval-scope grouping,
// not a single thread — it can now hold multiple named, deletable chats.
// "__all__" is the folder key for no folder selected (the original
// global-corpus behavior).
const ALL_PAPERS_KEY = "__all__";
export const threadKey = (collectionId: string | null) => collectionId ?? ALL_PAPERS_KEY;

const TITLE_MAX_LEN = 48;
const deriveTitle = (text: string) =>
  text.length > TITLE_MAX_LEN ? `${text.slice(0, TITLE_MAX_LEN).trimEnd()}…` : text;

interface ChatState {
  chats: Record<string, Chat>;
  activeChatId: string | null;
  isLoading: boolean;
  error: string | null;
  lastQuery: string | null;
  collectionId: string | null; // POLISH-005b — null = global, unscoped
  send: (query: string) => void;
  retry: () => void;
  setCollectionId: (id: string | null) => void;
  newChat: () => void; // shows the empty state; the next send() lazily creates the real chat
  selectChat: (id: string) => void;
  deleteChat: (id: string) => void;
}

let idCounter = 0;
const nextId = (prefix: string) => `${prefix}-${Date.now()}-${++idCounter}`;

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

// Fire-and-forget mirror to Postgres (src/models/chat.py's docstring has
// the full design: localStorage stays the UI's read source, this is a
// write-through backup so history survives a cleared browser and "delete"
// frees real server storage). Best-effort - local state is already updated
// regardless of whether this succeeds, so a sync hiccup never blocks or
// rolls back the UI. Skipped for chats with an old-format id (this
// session's earlier v0->v1 migration kept those as-is rather than forcing
// them to UUIDs) - only chats created after this feature get mirrored.
function syncChatToServer(chat: Chat) {
  if (!UUID_RE.test(chat.id)) return;
  const collectionId = chat.folderKey === ALL_PAPERS_KEY ? null : chat.folderKey;
  void litgraphApi.upsertChat(chat.id, chat.title, chat.messages, collectionId).catch(() => {
    // Best-effort - see comment above.
  });
}

// Most-recently-updated chat in a folder, or null if it has none — shared by
// setCollectionId (switch folder -> resume its last chat) and the old
// migration path (pick what was active before the upgrade).
function latestChatIn(chats: Record<string, Chat>, folderKey: string): string | null {
  const candidates = Object.values(chats).filter((c) => c.folderKey === folderKey);
  if (candidates.length === 0) return null;
  return candidates.reduce((a, b) => (b.updatedAt > a.updatedAt ? b : a)).id;
}

// Persisted (not session-only): a folder's whole point is picking up where
// you left off, so localStorage backs chats/activeChatId via zustand's
// persist middleware. isLoading/error/lastQuery stay effectively transient
// in practice (a stale "loading" flag surviving a refresh would wedge the
// UI) — persisted incidentally since this store has no partialize, same as
// before this change, not worth touching here.
export const useChatStore = create<ChatState>()(
  persist(
    (set, get) => {
      const runQuery = async (chatId: string, query: string, pushUserBubble: boolean) => {
        set((s) => {
          const chat = s.chats[chatId];
          if (!chat) return s;
          return {
            chats: {
              ...s.chats,
              [chatId]: pushUserBubble
                ? {
                    ...chat,
                    messages: [...chat.messages, { id: nextId("msg"), role: "user", content: query }],
                    updatedAt: Date.now(),
                  }
                : chat,
            },
            isLoading: true,
            error: null,
            lastQuery: query,
          };
        });

        try {
          const { data } = await litgraphApi.query(query, get().collectionId);
          set((s) => {
            const chat = s.chats[chatId];
            if (!chat) return { isLoading: false };
            return {
              chats: {
                ...s.chats,
                [chatId]: {
                  ...chat,
                  messages: [
                    ...chat.messages,
                    {
                      id: nextId("msg"),
                      role: "assistant",
                      content: data.answer,
                      citations: data.citations,
                      retrievalStats: data.retrieval_stats,
                      retrievedSubgraph: data.retrieved_subgraph,
                      warning: data.warning,
                    },
                  ],
                  updatedAt: Date.now(),
                },
              },
              isLoading: false,
            };
          });
          const synced = get().chats[chatId];
          if (synced) syncChatToServer(synced);
        } catch (err) {
          set({
            isLoading: false,
            error: apiErrorMessage(err, "Something went wrong answering that question."),
          });
        }
      };

      return {
        chats: {},
        activeChatId: null,
        isLoading: false,
        error: null,
        lastQuery: null,
        collectionId: null,

        send: (query: string) => {
          const trimmed = query.trim();
          if (!trimmed || get().isLoading) return;

          // Lazy chat creation: newChat()/switching to an empty folder just
          // clears activeChatId — no Chat object exists yet, so the sidebar
          // never fills up with empty untitled entries. The first real
          // message is what actually creates one.
          let chatId = get().activeChatId;
          if (!chatId || !get().chats[chatId]) {
            // Real UUID (not nextId's chat-<ts>-<n> scheme) so this chat
            // can be mirrored to Postgres via chats.id, a UUID column —
            // see syncChatToServer.
            chatId = crypto.randomUUID();
            const now = Date.now();
            set((s) => ({
              chats: {
                ...s.chats,
                [chatId as string]: {
                  id: chatId as string,
                  folderKey: threadKey(s.collectionId),
                  title: deriveTitle(trimmed),
                  messages: [],
                  createdAt: now,
                  updatedAt: now,
                },
              },
              activeChatId: chatId,
            }));
          }
          void runQuery(chatId, trimmed, true);
        },

        retry: () => {
          const q = get().lastQuery;
          const chatId = get().activeChatId;
          if (q && chatId && !get().isLoading) void runQuery(chatId, q, false);
        },

        // Resumes the folder's most-recently-updated chat, or shows the
        // empty state if it has none yet — doesn't wipe anything.
        setCollectionId: (id: string | null) =>
          set((s) => ({
            collectionId: id,
            activeChatId: latestChatIn(s.chats, threadKey(id)),
            error: null,
          })),

        newChat: () => set({ activeChatId: null, error: null }),

        selectChat: (id: string) => set({ activeChatId: id, error: null }),

        deleteChat: (id: string) => {
          // Local removal happens regardless of the server call's outcome
          // — losing local responsiveness over a sync hiccup would be
          // worse than a rare orphaned Postgres row.
          if (UUID_RE.test(id)) {
            void litgraphApi.deleteChat(id).catch(() => {});
          }
          set((s) => {
            const { [id]: _removed, ...rest } = s.chats;
            return {
              chats: rest,
              activeChatId: s.activeChatId === id ? null : s.activeChatId,
            };
          });
        },
      };
    },
    {
      name: "litgraph-chat-threads",
      version: 1,
      // v0 -> v1: one ChatMessage[] per folder (messagesByCollection)
      // becomes one Chat per folder in the new flat chats map, so existing
      // history survives the upgrade instead of vanishing. activeChatId is
      // set to whichever folder was selected before (collectionId was
      // already persisted), so a returning user's screen looks the same as
      // before the upgrade, just now reachable as a named chat-list entry.
      migrate: (persisted: unknown, version: number) => {
        if (version === 0 && persisted && typeof persisted === "object") {
          const old = persisted as {
            messagesByCollection?: Record<string, ChatMessage[]>;
            collectionId?: string | null;
          };
          const chats: Record<string, Chat> = {};
          const now = Date.now();
          for (const [folderKey, messages] of Object.entries(old.messagesByCollection ?? {})) {
            if (messages.length === 0) continue;
            const firstUser = messages.find((m) => m.role === "user");
            const id = nextId("chat");
            chats[id] = {
              id,
              folderKey,
              title: firstUser ? deriveTitle(firstUser.content) : "Previous chat",
              messages,
              createdAt: now,
              updatedAt: now,
            };
          }
          const collectionId = old.collectionId ?? null;
          return {
            ...old,
            chats,
            activeChatId: latestChatIn(chats, threadKey(collectionId)),
            collectionId,
          };
        }
        return persisted;
      },
    }
  )
);

// ChatPage reads this instead of reaching into chats itself.
export function useActiveMessages(): ChatMessage[] {
  const activeChatId = useChatStore((s) => s.activeChatId);
  const chats = useChatStore((s) => s.chats);
  return (activeChatId ? chats[activeChatId]?.messages : undefined) ?? [];
}

// ChatSidebar's chat list for the currently active folder, newest first.
export function useChatsInFolder(folderKey: string): Chat[] {
  const chats = useChatStore((s) => s.chats);
  return Object.values(chats)
    .filter((c) => c.folderKey === folderKey)
    .sort((a, b) => b.updatedAt - a.updatedAt);
}
