#!/bin/sh
# 生成 /etc/autosignworklist (周末调休上班日期，空格分隔 YYYYMMDD)
# 数据来源免费: https://github.com/NateScarlet/holiday-cn ，不需要 apikey

year="$(uci get autosign.@autosign[0].tianapidate 2>/dev/null)"
[ -n "$year" ] || year="$(date +%Y)"

if ! sh /usr/autosign/autosignfetch.sh "$year"; then
	logger -t autosign "get holiday data failed (year ${year}), keep old list"
	exit 1
fi

tr '\n' ' ' < /tmp/autosign.workdates | sed 's/[ ]*$//' > /etc/autosignworklist.new
mv /etc/autosignworklist.new /etc/autosignworklist
logger -t autosign "weekend work list updated(${year}): $(cat /etc/autosignworklist)"
