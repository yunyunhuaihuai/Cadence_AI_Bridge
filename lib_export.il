; Read-only, isolated Allegro 17.4 batch exporter for standalone .pad padstacks and .dra footprints.
; Launches on unnamed.brd (no drawing arg) inside an isolated HOME/TEMP/TMP/CDS_SITE worker.
; Never modifies or saves any design file.

procedure(siLibNormPath(p)
  let((s)
    s = p
    when(stringp(s)
      rexCompile("\\\\")
      s = rexReplace(s "/" 0)
      while(strlen(s) > 1 && substring(s strlen(s) 1) == "/"
        s = substring(s 1 strlen(s) - 1)
      )
      s = lowerCase(s)
    )
    s
  )
)

procedure(siLibReadFirstLine(filePath)
  let((fp line)
    line = ""
    when(isFile(filePath)
      fp = infile(filePath)
      when(fp
        gets(line fp)
        close(fp)
      )
    )
    when(stringp(line)
      rexCompile("[\r\n \t]+")
      line = rexReplace(line "" 0)
    )
    line
  )
)

procedure(siLibWriteReceipt(filePath status errMsg actualPid actualHome)
  let((rp)
    rp = outfile(filePath "w")
    when(rp
      fprintf(rp "status=%s\n" status)
      fprintf(rp "pid=%s\n" actualPid)
      fprintf(rp "home=%s\n" actualHome)
      when(errMsg
        fprintf(rp "error=%s\n" errMsg)
      )
      close(rp)
    )
  )
)

procedure(siLibClean(val)
  let((s)
    cond(
      (val == nil s = "")
      (val == t s = "t")
      (stringp(val) s = val)
      (symbolp(val) s = get_string(val))
      (fixp(val) s = sprintf(nil "%d" val))
      (floatp(val) s = sprintf(nil "%.8g" val))
      (t s = sprintf(nil "%L" val))
    )
    rexCompile("[\t\r\n]+")
    rexReplace(s " " 0)
  )
)

procedure(siLibFormatBBox(bb)
  if(bb && listp(bb) && length(bb) == 2 && listp(car(bb)) && listp(cadr(bb))
    sprintf(nil "%.6f,%.6f,%.6f,%.6f"
      float(xCoord(car(bb))) float(yCoord(car(bb)))
      float(xCoord(cadr(bb))) float(yCoord(cadr(bb))))
    ""
  )
)

procedure(siLibPairX(pt)
  if(pt && listp(pt) && length(pt) >= 1 sprintf(nil "%.6f" float(car(pt))) "")
)

procedure(siLibPairY(pt)
  if(pt && listp(pt) && length(pt) >= 2 sprintf(nil "%.6f" float(cadr(pt))) "")
)

procedure(siLibStartLayer(se)
  if(se && listp(se) && length(se) >= 1 siLibClean(car(se)) "")
)

procedure(siLibEndLayer(se)
  if(se && listp(se) && length(se) >= 2 siLibClean(cadr(se)) "")
)

procedure(siLibEmitPadLayer(cp relPath layerName padType figName bb off flash)
  fprintf(cp "pad_layer\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n"
    siLibClean(relPath) siLibClean(layerName) siLibClean(padType)
    siLibClean(figName) siLibFormatBBox(bb)
    siLibPairX(off) siLibPairY(off) siLibClean(flash))
)

procedure(siLibExportMain()
  let((expectedPid actualPid actualHome normHome normExpHome normFormal curDraw normDraw
       cp item relPath stem ps ip draPath ok normDra d units
       plist k v objs txtStr xStr yStr rStr)
    ; === Strict pre-flight isolation gate ===
    unless(boundp('siLibPidFile) && boundp('siLibExpectedHome) && boundp('siLibFormalRoot) &&
           boundp('siLibOutFile) && boundp('siLibReceiptFile) &&
           boundp('siLibPadList) && boundp('siLibDraList)
      error("Missing lib export metadata; refusing to run without isolation contract")
    )

    actualPid = sprintf(nil "%d" ipcGetPid())
    expectedPid = siLibReadFirstLine(siLibPidFile)
    actualHome = getShellEnvVar("HOME")
    unless(stringp(actualHome) actualHome = "")
    curDraw = axlGetDrawingName()
    unless(stringp(curDraw) curDraw = "")

    normHome = siLibNormPath(actualHome)
    normExpHome = siLibNormPath(siLibExpectedHome)
    normFormal = siLibNormPath(siLibFormalRoot)
    normDraw = siLibNormPath(curDraw)

    when(expectedPid == "" || actualPid != expectedPid
      siLibWriteReceipt(siLibReceiptFile "FAIL"
        sprintf(nil "PID mismatch: actual=%s expected=%s" actualPid expectedPid)
        actualPid actualHome)
      axlOSExit(2)
    )
    when(normHome != normExpHome
      siLibWriteReceipt(siLibReceiptFile "FAIL"
        sprintf(nil "HOME isolation mismatch: actual=%s expected=%s" actualHome siLibExpectedHome)
        actualPid actualHome)
      axlOSExit(2)
    )
    when(strlen(normFormal) > 0 && strncmp(normDraw normFormal strlen(normFormal)) == 0
      siLibWriteReceipt(siLibReceiptFile "FAIL"
        sprintf(nil "Refusing to operate inside formal project root: %s" curDraw)
        actualPid actualHome)
      axlOSExit(2)
    )

    cp = outfile(siLibOutFile "w")
    unless(cp
      siLibWriteReceipt(siLibReceiptFile "FAIL" "Cannot open lib output file" actualPid actualHome)
      axlOSExit(3)
    )

    ; Use millimeters precision 4 for explicit padstack inspection.
    axlDBChangeDesignUnits("millimeters" 4)

    ; === Standalone Padstack (.pad) explicit read ===
    foreach(item siLibPadList
      relPath = car(item)
      stem = cadr(item)
      ps = car(errset(axlLoadPadstack(stem)))
      if(!ps then
        fprintf(cp "pad_missing\t%s\t%s\n" siLibClean(relPath) siLibClean(stem))
      else
        fprintf(cp "pad_meta\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n"
          siLibClean(relPath) siLibClean(ps->name) siLibClean(ps->usage) siLibClean(ps->type)
          siLibClean(ps->isThrough) siLibClean(ps->plating) siLibClean(ps->padSuppresion)
          siLibClean(ps->uvia) siLibClean(ps->keepout) siLibClean(ps->pluralVia)
          siLibClean(ps->spanLockCount) siLibStartLayer(ps->startEnd) siLibEndLayer(ps->startEnd)
          siLibFormatBBox(ps->bBox))
        fprintf(cp "pad_drill\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n"
          siLibClean(relPath) siLibClean(ps->holeType)
          siLibClean(ps->drillDiameter) siLibClean(ps->drillSizeWidth) siLibClean(ps->drillSizeHeight)
          siLibPairX(ps->drillOffset) siLibPairY(ps->drillOffset)
          siLibPairX(ps->holeTolerance) siLibPairY(ps->holeTolerance)
          siLibPairX(ps->holeToleranceY) siLibPairY(ps->holeToleranceY)
          siLibClean(ps->drillNonStandard) siLibClean(ps->drillToolSize)
          siLibClean(ps->drillFigureName) siLibClean(ps->drillFigureWidth) siLibClean(ps->drillFigureHeight)
          siLibClean(ps->drillChar) siLibClean(ps->holeCounterType)
          siLibClean(ps->holeCounterAngle) siLibClean(ps->holeCounterDepth)
          siLibClean(ps->holeCounterDiameter) siLibClean(ps->backdrillDiameter)
          siLibClean(ps->multiDrillData))
        foreach(pad ps->pads
          siLibEmitPadLayer(cp relPath pad->layer pad->type pad->figureName pad->bBox pad->offset pad->flash)
        )
        foreach(tp list("REGULAR" "THERMAL" "ANTI" "KEEPOUT")
          ip = car(errset(axlDBGetPad(ps 'internal tp)))
          when(ip
            siLibEmitPadLayer(cp relPath "DEFAULT_INTERNAL" tp ip->figureName ip->bBox ip->offset ip->flash)
          )
        )
        fprintf(cp "pad_end\t%s\n" siLibClean(relPath))
      )
    )

    ; === Standalone Footprint (.dra) read ===
    foreach(item siLibDraList
      relPath = car(item)
      draPath = cadr(item)
      normDra = siLibNormPath(draPath)
      when(strlen(normFormal) > 0 && strncmp(normDra normFormal strlen(normFormal)) == 0
        close(cp)
        siLibWriteReceipt(siLibReceiptFile "FAIL"
          sprintf(nil "Refusing to open formal DRA: %s" draPath)
          actualPid actualHome)
        axlOSExit(2)
      )
      ok = errset(axlOpenDesign(?design draPath ?mode "wf" ?noMru t))
      if(!ok || !car(ok) then
        fprintf(cp "dra_error\t%s\tFailed to open staged DRA\n" siLibClean(relPath))
      else
        curDraw = axlGetDrawingName()
        unless(stringp(curDraw) curDraw = "")
        normDraw = siLibNormPath(curDraw)
        when(strlen(normFormal) > 0 && strncmp(normDraw normFormal strlen(normFormal)) == 0
          close(cp)
          siLibWriteReceipt(siLibReceiptFile "FAIL"
            sprintf(nil "Active DRA fell inside formal root: %s" curDraw)
            actualPid actualHome)
          axlOSExit(2)
        )
        d = axlDBGetDesign()
        units = axlDBGetDesignUnits()
        fprintf(cp "dra_meta\t%s\t%s\t%s\t%s\t%s\t%s\n"
          siLibClean(relPath) siLibClean(car(errset(axlCurrentDesign())))
          siLibClean(car(errset(axlDesignType(nil))))
          siLibClean(car(units)) siLibClean(cadr(units))
          siLibFormatBBox(d->bBox))
        when(d->prop
          plist = d->prop->??
          while(plist && cdr(plist)
            k = car(plist)
            v = cadr(plist)
            when(siLibClean(k) != "LAST_SAVED_NAME"
              fprintf(cp "dra_prop\t%s\t%s\t%s\n"
                siLibClean(relPath) siLibClean(k) siLibClean(v))
            )
            plist = cddr(plist)
          )
        )
        foreach(pin d->pins
          fprintf(cp "dra_pin\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n"
            siLibClean(relPath) siLibClean(pin->number) siLibClean(pin->name)
            siLibClean(if(pin->definition pin->definition->name ""))
            siLibPairX(pin->xy) siLibPairY(pin->xy)
            siLibClean(pin->rotation) siLibClean(pin->isThrough)
            siLibStartLayer(pin->startEnd) siLibEndLayer(pin->startEnd)
            siLibFormatBBox(pin->bBox))
        )
        foreach(psd d->padstacks
          fprintf(cp "dra_padstack\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n"
            siLibClean(relPath) siLibClean(psd->name) siLibClean(psd->usage)
            siLibClean(psd->type) siLibClean(psd->holeType) siLibClean(psd->drillDiameter)
            siLibClean(psd->plating) siLibClean(psd->isThrough)
            siLibStartLayer(psd->startEnd) siLibEndLayer(psd->startEnd))
        )
        axlClearSelSet()
        axlSetFindFilter(?enabled list("noall" "shapes" "lines" "text")
                         ?onButtons list("noall" "shapes" "lines" "text"))
        axlAddSelectAll()
        objs = axlGetSelSet()
        foreach(o objs
          txtStr = ""
          xStr = ""
          yStr = ""
          rStr = ""
          when(o->objType == "text"
            txtStr = siLibClean(o->text)
            xStr = siLibPairX(o->xy)
            yStr = siLibPairY(o->xy)
            rStr = siLibClean(o->rotation)
          )
          fprintf(cp "dra_obj\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n"
            siLibClean(relPath) siLibClean(o->objType) siLibClean(o->layer)
            siLibFormatBBox(o->bBox) txtStr xStr yStr rStr)
          when(o->prop
            plist = o->prop->??
            while(plist && cdr(plist)
              k = car(plist)
              v = cadr(plist)
              fprintf(cp "dra_obj_prop\t%s\t%s\t%s\t%s\n"
                siLibClean(relPath) siLibClean(o->layer) siLibClean(k) siLibClean(v))
              plist = cddr(plist)
            )
          )
        )
        axlClearSelSet()
        fprintf(cp "dra_end\t%s\n" siLibClean(relPath))
      )
    )

    fprintf(cp "done\n")
    close(cp)
    siLibWriteReceipt(siLibReceiptFile "OK" nil actualPid actualHome)
  )
)

siLibExportMain()
