#!/bin/sh
# 免费获取中国法定节假日安排（无需 API KEY，多源自动切换，国内源优先）
#
# 数据源（按顺序尝试，任一成功即止）:
#   1) registry.npmmirror.com  的 npm 包 chinese-days yearly json（国内 CDN）
#   2) unpkg.com               同包
#   3) timor.tech              免费节假日接口（国内站）
#   4) holiday-cn              jsDelivr / raw.githubusercontent（海外兜底）
#
# 用法: autosignfetch.sh <年份>
# 输出: /tmp/autosign.offdates  休息日(放假)     YYYYMMDD 每行一个
#       /tmp/autosign.workdates 调休上班日(补班) YYYYMMDD 每行一个

year="$1"
case "$year" in
	[0-9][0-9][0-9][0-9]) ;;
	*) year="$(date +%Y)" ;;
esac

# 每次调用使用带进程号的独立临时文件，两个脚本并发调用时互不干扰
tmpjson="/tmp/autosign.holiday.${year}.raw"
offfile="/tmp/autosign.offdates"
workfile="/tmp/autosign.workdates"
pid="$$"
dl="${tmpjson}.dl.${pid}"
offtmp="${offfile}.${pid}"
worktmp="${workfile}.${pid}"
objs="/tmp/autosign.objs.${pid}"
secf="/tmp/autosign.sec.${pid}"

cleanup() {
	rm -f "$dl" "$offtmp" "$worktmp" "$offtmp.s" "$worktmp.s" "$objs" "$secf"
}

# 10 分钟内已下载过则直接复用，避免两个脚本重复下载
if [ -s "$tmpjson" ] && [ -n "$(find "$tmpjson" -mmin -10 2>/dev/null)" ]; then
	:
else
	got=""
	for url in \
		"https://registry.npmmirror.com/chinese-days/latest/files/dist/years/${year}.json" \
		"https://unpkg.com/chinese-days/dist/years/${year}.json" \
		"https://timor.tech/api/holiday/year/${year}" \
		"https://cdn.jsdelivr.net/gh/NateScarlet/holiday-cn@master/${year}.json" \
		"https://fastly.jsdelivr.net/gh/NateScarlet/holiday-cn@master/${year}.json" \
		"https://raw.githubusercontent.com/NateScarlet/holiday-cn/master/${year}.json"
	do
		curl -k -s -L -A "Mozilla/5.0 (Windows NT 10.0; Win64; x64)" \
			--retry 2 --retry-delay 2 --connect-timeout 8 -m 20 \
			-o "$dl" "$url"
		if grep -q '"holidays"' "$dl" 2>/dev/null \
			|| grep -q '"isOffDay"' "$dl" 2>/dev/null \
			|| grep -q '"holiday":true' "$dl" 2>/dev/null; then
			mv "$dl" "$tmpjson"
			got="1"
			break
		fi
		rm -f "$dl"
	done
	[ -n "$got" ] || { cleanup; exit 1; }
fi

[ -s "$tmpjson" ] || { cleanup; exit 1; }

: > "$offtmp"
: > "$worktmp"

if grep -q '"holidays"' "$tmpjson"; then
	# --- chinese-days: {"holidays":{date:..},"workdays":{date:..},"inLieuDays":{..}}
	tr -d ' \t\r\n' < "$tmpjson" \
		| sed 's/"workdays"/\n@@WORK@@\n/; s/"inLieuDays"/\n@@LIEU@@\n/; s/"holidays"/\n@@HOL@@\n/' \
		> "$secf"
	sec=""
	while IFS= read -r line || [ -n "$line" ]; do
		case "$line" in
			@@HOL@@|@@WORK@@|@@LIEU@@) sec="$line"; continue ;;
		esac
		case "$sec" in
			@@HOL@@)	out="$offtmp" ;;
			@@WORK@@)	out="$worktmp" ;;
			*)		continue ;;
		esac
		printf '%s\n' "$line" | tr '"' '\n' \
			| grep -E '^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]$' \
			| tr -d '-' >> "$out"
	done < "$secf"

elif grep -q '"isOffDay"' "$tmpjson"; then
	# --- holiday-cn: {"days":[{"name":"..","date":"YYYY-MM-DD","isOffDay":true}]}
	tr -d ' \t\r\n' < "$tmpjson" | sed 's/},{/}\n{/g' > "$objs"
	while IFS= read -r obj || [ -n "$obj" ]; do
		d="$(printf '%s' "$obj" | sed -n 's/.*"date":"\([0-9]\{4\}\)-\([0-9]\{2\}\)-\([0-9]\{2\}\)".*/\1\2\3/p')"
		[ -n "$d" ] || continue
		case "$obj" in
			*'"isOffDay":true'*)	echo "$d" >> "$offtmp" ;;
			*'"isOffDay":false'*)	echo "$d" >> "$worktmp" ;;
		esac
	done < "$objs"

else
	# --- timor.tech: {"code":0,"holiday":{"01-01":{"holiday":true,...,"date":"YYYY-MM-DD"}}}
	sed 's/,"[0-9][0-9]-[0-9][0-9]":{/\n&/g' "$tmpjson" > "$objs"
	while IFS= read -r obj || [ -n "$obj" ]; do
		d="$(printf '%s' "$obj" | sed -n 's/.*"date":"\([0-9]\{4\}\)-\([0-9]\{2\}\)-\([0-9]\{2\}\)".*/\1\2\3/p')"
		[ -n "$d" ] || continue
		case "$obj" in
			*'"holiday":true'*)	echo "$d" >> "$offtmp" ;;
			*'"holiday":false'*)	echo "$d" >> "$worktmp" ;;
		esac
	done < "$objs"
fi

if [ ! -s "$offtmp" ]; then
	cleanup
	exit 1
fi

# 去重排序后原子替换，便于查看和匹配
sort -u "$offtmp" > "$offtmp.s" && mv "$offtmp.s" "$offfile"
sort -u "$worktmp" > "$worktmp.s" && mv "$worktmp.s" "$workfile"
cleanup
exit 0
