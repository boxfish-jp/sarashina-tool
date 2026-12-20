/// <reference types="@vicinae/api">

/*
 * This file is auto-generated from the extension's manifest.
 * Do not modify manually. Instead, update the `package.json` file.
 */

type ExtensionPreferences = {
  /** ソケットパス - ASR Sarashina サーバの Unix ソケット。空の場合は $XDG_RUNTIME_DIR/asr-sarashina.sock を使う */
	"socket-path"?: string;
}

declare type Preferences = ExtensionPreferences

declare namespace Preferences {
  /** Command: ASR Sarashina で文字起こし */
	export type Transcribe = Omit<ExtensionPreferences, never> & {
		
	}
}

declare namespace ToolPreferences {
  
}

declare namespace Arguments {
  /** Command: ASR Sarashina で文字起こし */
	export type Transcribe = {
		
	}
}