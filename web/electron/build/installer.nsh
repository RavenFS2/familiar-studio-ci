; Windows NSIS does not consume build.protocols. Register links at install time.
!macro RegisterFamiliarProtocol SCHEME
  WriteRegStr SHCTX "Software\Classes\${SCHEME}" "" "URL:Familiar Studio session link"
  WriteRegStr SHCTX "Software\Classes\${SCHEME}" "URL Protocol" ""
  WriteRegStr SHCTX "Software\Classes\${SCHEME}\DefaultIcon" "" '"$INSTDIR\${APP_EXECUTABLE_FILENAME}",0'
  WriteRegStr SHCTX "Software\Classes\${SCHEME}\shell\open\command" "" '"$INSTDIR\${APP_EXECUTABLE_FILENAME}" "%1"'
!macroend

!macro UnregisterFamiliarProtocol SCHEME
  ReadRegStr $R0 SHCTX "Software\Classes\${SCHEME}\shell\open\command" ""
  ; A different application may have taken ownership since installation.
  ${If} $R0 == '"$INSTDIR\${APP_EXECUTABLE_FILENAME}" "%1"'
    DeleteRegKey SHCTX "Software\Classes\${SCHEME}"
  ${EndIf}
!macroend

!macro customInstall
  !insertmacro RegisterFamiliarProtocol "familiarstudio"
  ; Retire an alias owned by this exact install; never touch another handler.
  !insertmacro UnregisterFamiliarProtocol "omnigent"
!macroend

!macro customUnInstall
  !insertmacro UnregisterFamiliarProtocol "familiarstudio"
  !insertmacro UnregisterFamiliarProtocol "omnigent"
!macroend
