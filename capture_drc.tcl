# Replay the rules read from the staged OPJ through Capture's native DRC action.
proc siReviewDrc {folder workDesign workProject automatic} {
    set active [siReviewOpen $workDesign $workProject]
    set report "[file rootname $workDesign].DRC"
    ui::PMActivate $workProject
    SelectPMItem "./[file tail $workDesign]"
    if {$automatic} {
        package require OrHandlerDRCConfig
        set data [orjson_parse [capGetDRCConfigData]]
        if {[orjson_as_string [orjson_get $data RunCustomRules]] eq "1"} {
            error "Custom DRC rules require interactive review."
        }
        foreach key {DesignName DesignPath DesignDirectory DefaultERCMatrix} {
            orjson_pop_back $data $key
        }
        # Match the settings submitted by Run on Design. Keep the rules, ERC matrix and modes
        # supplied by Capture. The background worker suppresses display of the finished report.
        foreach {key value} [list DoModal 1 Scope 0 Action 0 ReportFileName $report ShowDRCOutput 0] {
            orjson_pop_back $data $key
            orjson_push_back $data [orjson_new_a $key $value]
        }
        set ::siReviewDrcPayload [orjson_write $data]
        orjson_delete $data
        set output [open [file join $folder drc-rules.json] w]
        fconfigure $output -encoding utf-8
        puts $output $::siReviewDrcPayload
        close $output
        set dialog ::OrHandlerDRCConfig::capDRCConfigLaunchWidget
        rename $dialog ::OrHandlerDRCConfig::siReviewOriginalDialog
        proc ::OrHandlerDRCConfig::capDRCConfigLaunchWidget {} {return $::siReviewDrcPayload}
        try {
            siReviewProgress "running whole-design DRC"
            Menu "PCB::Design Rules Check"
        } finally {
            rename $dialog {}
            rename ::OrHandlerDRCConfig::siReviewOriginalDialog $dialog
            unset ::siReviewDrcPayload
        }
    } else {
        puts "Choose Run on Design. Keep the staged report path: $report"
        Menu "PCB::Design Rules Check"
    }
    if {![file isfile $report] || [file size $report] == 0} {
        error "No whole-design DRC report was produced."
    }
    file copy -force $report [file join $folder schematic.drc]
    set receipt [file join $folder drc-complete.txt]
    set out [open "${receipt}.tmp" w]
    puts $out "Capture PCB Design Rules Check"
    puts $out $active
    close $out
    file rename -force "${receipt}.tmp" $receipt
}
