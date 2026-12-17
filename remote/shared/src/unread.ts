export function messageReadState(previous: { version: string; unread: boolean } | undefined, version: string, visible: boolean): { version: string; unread: boolean } {
  if (!previous) return { version, unread: false };
  const newMessage = version > previous.version && version.split("\n")[1] !== previous.version.split("\n")[1];
  return {
    version: version > previous.version ? version : previous.version,
    unread: !visible && (previous.unread || newMessage),
  };
}
