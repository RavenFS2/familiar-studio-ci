import { useIsEmbedded } from "@/lib/embedded";
import { useSearchParams } from "@/lib/routing";
import { ChatPage } from "./ChatPage";
import { JarvisHomePage } from "./JarvisHomePage";

/** Keep the composer mounted when an ordinary draft becomes a conversation. */
export function ChatDestination({ home = false }: { home?: boolean }) {
  const [search] = useSearchParams();
  const embedded = useIsEmbedded();
  return home && !embedded && search.size === 0 ? <JarvisHomePage /> : <ChatPage />;
}
