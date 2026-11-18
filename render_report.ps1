param([Parameter(Mandatory=$true)][string]$InputPath,[Parameter(Mandatory=$true)][string]$OutputPath)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Drawing
$reportData=Get-Content -LiteralPath $InputPath -Raw -Encoding UTF8 | ConvertFrom-Json
$width=1200
$probeBitmap=New-Object System.Drawing.Bitmap 8,8
$probeGraphics=[System.Drawing.Graphics]::FromImage($probeBitmap)
$fontFamily='Microsoft YaHei'
$fonts=@{}
foreach($size in @(22,26,30,34,38,42,56,68)){
  $fonts[$size]=New-Object System.Drawing.Font($fontFamily,$size,[System.Drawing.FontStyle]::Regular,[System.Drawing.GraphicsUnit]::Pixel)
}
$bold=New-Object System.Drawing.Font($fontFamily,56,[System.Drawing.FontStyle]::Bold,[System.Drawing.GraphicsUnit]::Pixel)
$script:blocks=New-Object System.Collections.Generic.List[object]
$script:y=70
function Height([string]$text,[int]$size,[int]$lineWidth){
  return [int][Math]::Ceiling($probeGraphics.MeasureString($text,$fonts[$size],$lineWidth).Height)+8
}
function AddText([string]$text,[int]$size=30,[string]$color='#58606b',[int]$gap=20){
  if([string]::IsNullOrWhiteSpace($text)){return}
  $h=Height $text $size 1060
  $script:blocks.Add(@{kind='text';text=$text;size=$size;color=$color;y=$script:y;h=$h})
  $script:y+=$h+$gap
}
function Card([string]$title,[string]$body,[string]$number){
  $th=Height $title 38 930;$bh=Height $body 30 1000
  $h=40+$th+20+$bh+40
  $script:blocks.Add(@{kind='card';title=$title;body=$body;number=$number;y=$script:y;h=$h;th=$th})
  $script:y+=$h+24
}
$isDaily=$reportData.kind -eq 'report_daily'
AddText $(if($isDaily){'CHENG / DAILY BRIEF · 群聊日报'}else{'CHENG / WEEKLY BRIEF · 群聊周报'}) 22 '#46766b' 28
AddText $reportData.group_name 30 '#142520' 18
AddText $reportData.title 56 '#142520' 18
AddText $reportData.period 26 '#7b8583' 32
AddText $reportData.summary 34 '#46544f' 32
$script:blocks.Add(@{kind='metrics';y=$script:y;h=160});$script:y+=194
AddText $reportData.coverage 26 '#806342' 36
AddText $(if($isDaily){'TOPICS / 今日讨论'}else{'TOPICS / 本周讨论'}) 22 '#7b8583' 22
$index=1
foreach($topic in $reportData.topics){Card $topic.title $topic.summary ('{0:00}' -f $index);$index++}
if($reportData.actions.Count -gt 0){
  $script:y+=14;AddText 'NEXT / 待办与后续' 22 '#7b8583' 22
  foreach($action in $reportData.actions){Card '待办' $action '→'}
}
if($reportData.questions.Count -gt 0){
  $script:y+=14;AddText 'OPEN / 尚待明确' 22 '#7b8583' 22
  foreach($question in $reportData.questions){Card '待确认' $question '?'}
}
if($reportData.leaderboard.Count -gt 0){
  $script:y+=16;AddText 'MEMBERS / 文字讨论活跃榜' 22 '#7b8583' 20
  $script:blocks.Add(@{kind='ranking';y=$script:y;h=70+($reportData.leaderboard.Count*76)})
  $script:y+=90+($reportData.leaderboard.Count*76)
}
AddText '仅统计平台已接收的本群成员文字；不包含图片、语音和机器人自发消息。成员使用编号显示。' 22 '#8a9290' 12
AddText $reportData.footer 22 '#8a9290' 12
$imageHeight=$script:y+50
if($imageHeight -gt 8100){throw 'Report exceeds the supported image height; shorten the report before sending.'}
$bitmap=New-Object System.Drawing.Bitmap $width,$imageHeight
$graphics=[System.Drawing.Graphics]::FromImage($bitmap)
$graphics.Clear([System.Drawing.Color]::White)
$graphics.SmoothingMode=[System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
$graphics.TextRenderingHint=[System.Drawing.Text.TextRenderingHint]::AntiAliasGridFit
function Brush([string]$hex){return New-Object System.Drawing.SolidBrush([System.Drawing.ColorTranslator]::FromHtml($hex))}
function Box([float]$x,[float]$top,[float]$w,[float]$h,[string]$color,[float]$radius=24){
  $path=New-Object System.Drawing.Drawing2D.GraphicsPath
  $d=$radius*2
  $path.AddArc($x,$top,$d,$d,180,90);$path.AddArc($x+$w-$d,$top,$d,$d,270,90)
  $path.AddArc($x+$w-$d,$top+$h-$d,$d,$d,0,90);$path.AddArc($x,$top+$h-$d,$d,$d,90,90);$path.CloseFigure()
  $brush=Brush $color;$graphics.FillPath($brush,$path);$brush.Dispose();$path.Dispose()
}
function Text([string]$text,[int]$size,[string]$color,[float]$x,[float]$top,[float]$w,[float]$h){
  $brush=Brush $color;$rectangle=New-Object System.Drawing.RectangleF($x,$top,$w,$h)
  $graphics.DrawString($text,$fonts[$size],$brush,$rectangle);$brush.Dispose()
}
foreach($block in $script:blocks){
  switch($block.kind){
    'text' {Text $block.text $block.size $block.color 70 $block.y 1060 $block.h}
    'metrics' {
      $values=@([string]$reportData.message_count,[string]$reportData.topic_count,[string]$reportData.member_count)
      $labels=@('成员文字消息',$(if($isDaily){'今日主题'}else{'本周主题'}),'参与成员')
      for($n=0;$n -lt 3;$n++){
        $x=70+$n*360;Box $x $block.y 340 160 '#f3f6f5'
        Text $values[$n] 68 '#172b25' ($x+24) ($block.y+16) 292 86
        Text $labels[$n] 26 '#76827e' ($x+26) ($block.y+110) 290 40
      }
    }
    'card' {
      Box 70 $block.y 1060 $block.h '#f5f7f6'
      Box 98 ($block.y+36) 56 56 '#e0eee8' 14
      Text $block.number 26 '#376653' 109 ($block.y+46) 48 50
      Text $block.title 38 '#22362d' 174 ($block.y+33) 920 ($block.th+10)
      Text $block.body 30 '#59665f' 100 ($block.y+45+$block.th+20) 1000 ($block.h-$block.th-55)
    }
    'ranking' {
      Box 70 $block.y 1060 $block.h '#f3f6f5'
      $row=0
      foreach($member in $reportData.leaderboard){
        $top=$block.y+30+$row*76
        Box 100 $top 48 48 $(if($row -eq 0){'#27644e'}else{'#dde9e3'}) 12
        Text ([string]($row+1)) 26 $(if($row -eq 0){'#ffffff'}else{'#4e665a'}) 113 ($top+7) 40 40
        Text $member.label 30 '#293f34' 176 ($top+4) 650 50
        Text ($member.count.ToString()+' 条') 30 '#4d6258' 930 ($top+4) 180 50
        $row++
      }
    }
  }
}
$codec=[System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | Where-Object MimeType -eq 'image/jpeg'
$parameters=New-Object System.Drawing.Imaging.EncoderParameters 1
$parameters.Param[0]=New-Object System.Drawing.Imaging.EncoderParameter([System.Drawing.Imaging.Encoder]::Quality,[long]95)
$bitmap.Save($OutputPath,$codec,$parameters)
$graphics.Dispose();$bitmap.Dispose();$probeGraphics.Dispose();$probeBitmap.Dispose()
foreach($font in $fonts.Values){$font.Dispose()};$bold.Dispose();$parameters.Dispose()
Write-Output ([ordered]@{width=$width;height=$imageHeight;format='jpeg'} | ConvertTo-Json -Compress)
