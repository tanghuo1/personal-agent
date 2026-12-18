// 语音输入：MediaRecorder 录音 → /api/transcribe → 插入光标处（从 App.tsx 拆出）。
// 作为自定义 hook 在 App 内调用，保留原有状态与生命周期语义。

import {
  useEffect,
  useRef,
  useState,
  type Dispatch,
  type RefObject,
  type SetStateAction,
} from "react";
import { httpOrigin, type ConnectionInfo } from "./protocol";
import type { DictationState } from "./AppParts";

export function useDictation({
  conn,
  textareaRef,
  draft,
  setDraft,
}: {
  conn: ConnectionInfo;
  textareaRef: RefObject<HTMLTextAreaElement>;
  draft: string;
  setDraft: Dispatch<SetStateAction<string>>;
}) {
  /** 语音输入：MediaRecorder 录音 → /api/transcribe → 插入光标处。 */
  const [dictationState, setDictationState] = useState<DictationState>("idle");
  const [dictationError, setDictationError] = useState<string | null>(null);
  const [recordSeconds, setRecordSeconds] = useState(0);
  const recorderRef = useRef<MediaRecorder | null>(null);
  const recordChunksRef = useRef<Blob[]>([]);
  const mediaStreamRef = useRef<MediaStream | null>(null);
  const recordTimerRef = useRef<number | undefined>(undefined);
  const recordStartedRef = useRef(0);
  const dictationMountedRef = useRef(true);

  // -------------------------------------------------------------------------
  // P4-5 语音输入：MediaRecorder → /api/transcribe → 插入光标处
  // -------------------------------------------------------------------------
  const stopMediaTracks = () => {
    const stream = mediaStreamRef.current;
    mediaStreamRef.current = null;
    stream?.getTracks().forEach((track) => {
      try {
        track.stop();
      } catch {
        // 轨道已结束。
      }
    });
  };

  const insertDictation = (text: string) => {
    const el = textareaRef.current;
    const current = el?.value ?? draft;
    const start = el?.selectionStart ?? current.length;
    const end = el?.selectionEnd ?? current.length;
    setDraft(`${current.slice(0, start)}${text}${current.slice(end)}`);
    requestAnimationFrame(() => {
      const node = textareaRef.current;
      if (!node) return;
      const position = start + text.length;
      node.focus();
      try {
        node.setSelectionRange(position, position);
      } catch {
        // 某些环境不支持 selection API；文本已插入即可。
      }
    });
  };

  const uploadDictation = async (blob: Blob) => {
    try {
      const response = await fetch(
        `${httpOrigin(conn.wsUrl)}/api/transcribe?language=zh`,
        {
          method: "POST",
          headers: {
            "X-PA-Token": conn.token,
            "Content-Type": blob.type || "audio/webm",
          },
          body: blob,
        },
      );
      let body: unknown = null;
      try {
        body = await response.json();
      } catch {
        body = null;
      }
      const payload =
        typeof body === "object" && body !== null
          ? (body as Record<string, unknown>)
          : {};
      if (!response.ok) {
        const detail =
          typeof payload.error === "string" && payload.error
            ? payload.error
            : `HTTP ${response.status}`;
        throw new Error(
          detail.startsWith("语音转写") ? detail : `语音转写失败：${detail}`,
        );
      }
      const text = typeof payload.text === "string" ? payload.text.trim() : "";
      if (!text) throw new Error("语音转写失败：没有识别到语音内容");
      if (!dictationMountedRef.current) return;
      insertDictation(text);
      setDictationState("idle");
      setDictationError(null);
    } catch (error) {
      if (!dictationMountedRef.current) return;
      const detail =
        error instanceof TypeError
          ? "网络连接失败，请检查 daemon 是否在运行。"
          : error instanceof Error
            ? error.message
            : String(error);
      setDictationState("error");
      setDictationError(
        detail.startsWith("语音转写") ? detail : `语音转写失败：${detail}`,
      );
    }
  };

  const handleRecordingStop = (recorder: MediaRecorder) => {
    if (recordTimerRef.current !== undefined) {
      window.clearInterval(recordTimerRef.current);
      recordTimerRef.current = undefined;
    }
    stopMediaTracks();
    recorderRef.current = null;
    const blob = new Blob(recordChunksRef.current, {
      type: recorder.mimeType || "audio/webm",
    });
    recordChunksRef.current = [];
    if (!dictationMountedRef.current) return;
    if (blob.size === 0) {
      setDictationState("error");
      setDictationError("没有录到音频，请重试。");
      return;
    }
    setDictationState("transcribing");
    void uploadDictation(blob);
  };

  const startRecording = async () => {
    setDictationError(null);
    if (
      typeof navigator === "undefined" ||
      !navigator.mediaDevices?.getUserMedia ||
      typeof MediaRecorder === "undefined"
    ) {
      setDictationState("error");
      setDictationError(
        "当前浏览器不支持录音（需要 MediaRecorder / getUserMedia）。",
      );
      return;
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (!dictationMountedRef.current) {
        stream.getTracks().forEach((track) => track.stop());
        return;
      }
      mediaStreamRef.current = stream;
      let recorder: MediaRecorder;
      try {
        const preferred = "audio/webm;codecs=opus";
        recorder = MediaRecorder.isTypeSupported?.(preferred)
          ? new MediaRecorder(stream, { mimeType: preferred })
          : new MediaRecorder(stream);
      } catch {
        recorder = new MediaRecorder(stream);
      }
      recordChunksRef.current = [];
      recorder.ondataavailable = (event) => {
        if (event.data && event.data.size > 0) {
          recordChunksRef.current.push(event.data);
        }
      };
      recorder.onstop = () => handleRecordingStop(recorder);
      recorder.onerror = () => {
        if (recordTimerRef.current !== undefined) {
          window.clearInterval(recordTimerRef.current);
          recordTimerRef.current = undefined;
        }
        stopMediaTracks();
        recorderRef.current = null;
        setDictationState("error");
        setDictationError("录音失败，请重试。");
      };
      recorderRef.current = recorder;
      recordStartedRef.current = Date.now();
      setRecordSeconds(0);
      setDictationState("recording");
      recorder.start();
      recordTimerRef.current = window.setInterval(() => {
        setRecordSeconds(
          Math.floor((Date.now() - recordStartedRef.current) / 1000),
        );
      }, 1000);
    } catch (error) {
      stopMediaTracks();
      const name = (error as { name?: string } | null)?.name;
      setDictationState("error");
      if (
        name === "NotAllowedError" ||
        name === "SecurityError" ||
        name === "PermissionDeniedError"
      ) {
        setDictationError(
          "麦克风权限被拒绝：请在系统/浏览器设置中允许后重试。",
        );
      } else {
        const detail = error instanceof Error ? error.message : String(error);
        setDictationError(`无法打开麦克风：${detail}`);
      }
    }
  };

  const stopRecording = () => {
    if (recordTimerRef.current !== undefined) {
      window.clearInterval(recordTimerRef.current);
      recordTimerRef.current = undefined;
    }
    const recorder = recorderRef.current;
    if (recorder && recorder.state !== "inactive") {
      try {
        recorder.stop();
      } catch {
        stopMediaTracks();
        recorderRef.current = null;
        setDictationState("error");
        setDictationError("停止录音失败，请重试。");
      }
    } else {
      stopMediaTracks();
      setDictationState("idle");
    }
  };

  const toggleDictation = () => {
    if (dictationState === "recording") {
      stopRecording();
      return;
    }
    if (dictationState === "transcribing") return;
    void startRecording();
  };

  useEffect(() => {
    dictationMountedRef.current = true;
    return () => {
      dictationMountedRef.current = false;
      if (recordTimerRef.current !== undefined) {
        window.clearInterval(recordTimerRef.current);
        recordTimerRef.current = undefined;
      }
      const recorder = recorderRef.current;
      if (recorder && recorder.state !== "inactive") {
        try {
          recorder.stop();
        } catch {
          // 组件卸载时录音器可能已失效。
        }
      }
      recorderRef.current = null;
      stopMediaTracks();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  return {
    dictationState,
    setDictationState,
    dictationError,
    setDictationError,
    recordSeconds,
    toggleDictation,
  };
}
