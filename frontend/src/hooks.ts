import { useEffect, useRef } from "react";

/** Run `fn` now and every `ms` until unmount or `deps` change; always calls the latest `fn`. */
export function usePoll(fn: () => unknown, ms: number, deps: unknown[]): void {
  const ref = useRef(fn);
  ref.current = fn;
  useEffect(() => {
    void ref.current();
    const id = setInterval(() => void ref.current(), ms);
    return () => clearInterval(id);
  }, deps); // the interval restarts only when `deps` change; `fn` is read through the ref
}
