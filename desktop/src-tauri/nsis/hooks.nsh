; AgentOpsFlow Desktop NSIS hooks
; Give uninstall.exe the same brand icon as the installer & main binary,
; and nudge Windows Shell to refresh shortcut/executable icon caches on install/upgrade.
!define MUI_UNICON "${TAURIDIR}\icons\icon.ico"

!macro NSIS_HOOK_POSTINSTALL
  System::Call 'shell32::SHChangeNotify(i 0x08000000, i 0, p 0, p 0)'
!macroend

!macro NSIS_HOOK_POSTUNINSTALL
  System::Call 'shell32::SHChangeNotify(i 0x08000000, i 0, p 0, p 0)'
!macroend
