; Used by electron-builder for the setup program of Windows.
; The update runs it with /S on a screen that nobody watches. Its message about an old version that cannot be removed has
; no default answer and would stay open for ever, so it is replaced here by the same with one.
!macro AVAKIOSC_UNINSTALL_CHECK
  ${if} ${errors}
    DetailPrint `Uninstall was not successful. Not able to launch uninstaller!`
  ${elseif} $R0 != 0
    MessageBox MB_OK|MB_ICONEXCLAMATION "$(uninstallFailed): $R0" /SD IDOK
    DetailPrint `Uninstall was not successful. Uninstaller error code: $R0.`
    SetErrorLevel 2
    Quit
  ${endif}
!macroend

!macro customUnInstallCheck
  !insertmacro AVAKIOSC_UNINSTALL_CHECK
!macroend

!macro customUnInstallCheckCurrentUser
  !insertmacro AVAKIOSC_UNINSTALL_CHECK
!macroend
