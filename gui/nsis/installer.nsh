!macro customUnInstall
  DetailPrint "Stopping AskRex background runtime..."
  nsExec::ExecToLog '"$INSTDIR\resources\python\python.exe" -I -m rex.background.cli stop --runtime-root "$APPDATA\rex-gui" --wait-seconds 15'
  Pop $0

  ; Remove only startup tasks whose registered action launches this
  ; installation's interpreter (runtime-root scoped tasks and the pre-scoping
  ; shared name). Tasks of other installations, review builds or test
  ; profiles are left untouched. The command confirms each removal.
  DetailPrint "Removing this installation's AskRex background startup tasks..."
  nsExec::ExecToLog '"$INSTDIR\resources\python\python.exe" -I -m rex.background.cli remove-installation-startup --runtime-root "$APPDATA\rex-gui" --pythonw-path "$INSTDIR\resources\python\pythonw.exe"'
  Pop $0
  ${If} $0 != 0
    Abort "AskRex could not confirm removal of the background startup task."
  ${EndIf}
!macroend
