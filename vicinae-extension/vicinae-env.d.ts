/// <reference types="@vicinae/api">

/*
 * This file is auto-generated from the extension's manifest.
 * Do not modify manually. Instead, update the `package.json` file.
 */

type ExtensionPreferences = {
  /** ソケットパス - live_asr サーバの Unix ソケット。空の場合は $XDG_RUNTIME_DIR/live-asr.sock を使う */
	"socket-path"?: string;
}

declare type Preferences = ExtensionPreferences

declare namespace Preferences {
  /** Command: 文字起こしを開始 */
	export type Transcribe = Omit<ExtensionPreferences, never> & {
		
	}
}

declare namespace ToolPreferences {
  
}

declare namespace Arguments {
  /** Command: 文字起こしを開始 */
	export type Transcribe = {
		
	}
}