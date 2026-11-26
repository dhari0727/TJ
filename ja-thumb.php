<?php
/**
 * Screen-sized copies of uploaded photos.
 *
 *   ja_thumb('uploads/abc.png', 800)  -> 'uploads/thumbs/800-abc.png.webp' (made on first use)
 *
 * Anything that cannot or need not be resized comes back unchanged, so callers can use it blindly.
 * Call ja_thumb_purge() wherever an uploaded file is deleted: no copy may outlive its original.
 */
const JA_THUMB_WIDTHS = [480, 800, 1600];

function ja_thumb($rel, $width = 800) {
    $rel = (string)$rel;
    if (!in_array($width, JA_THUMB_WIDTHS, true) || !preg_match('#^uploads/([A-Za-z0-9_\-]{1,120}\.(?:jpe?g|png|webp))$#i', $rel, $m)) return $rel;
    $src = __DIR__ . '/' . $rel;
    if (!is_file($src) || !function_exists('imagewebp')) return $rel;
    $outRel = 'uploads/thumbs/' . $width . '-' . $m[1] . '.webp';
    $out = __DIR__ . '/' . $outRel;
    if (is_file($out) && filemtime($out) >= filemtime($src)) return $outRel;

    $info = @getimagesize($src);
    if (!$info) return $rel;
    [$w, $h, $type] = $info;
    if (filesize($src) < 150 * 1024 && $w <= $width) return $rel;          // already small
    $limit = ini_get('memory_limit');
    $limit = $limit === '-1' ? PHP_INT_MAX : (int)$limit * (stripos($limit, 'G') ? 1073741824 : 1048576);
    if ($w * $h * 10 > $limit - memory_get_usage()) return $rel;           // too large to decode safely
    if (!is_dir(dirname($out)) && !@mkdir(dirname($out), 0755, true)) return $rel;

    $img = $type === IMAGETYPE_JPEG ? @imagecreatefromjpeg($src)
         : ($type === IMAGETYPE_PNG ? @imagecreatefrompng($src) : ($type === IMAGETYPE_WEBP ? @imagecreatefromwebp($src) : false));
    if (!$img) return $rel;

    $turn = 0;                                                             // phone photos: apply the EXIF rotation
    if ($type === IMAGETYPE_JPEG && function_exists('exif_read_data')) {
        $o = (int)(@exif_read_data($src)['Orientation'] ?? 1);
        $turn = [3 => 180, 6 => -90, 8 => 90][$o] ?? 0;
    }
    $shownW = abs($turn) === 90 ? $h : $w;
    $scale = min(1, $width / $shownW);
    $nw = max(1, (int)round($w * $scale)); $nh = max(1, (int)round($h * $scale));
    $dst = imagecreatetruecolor($nw, $nh);
    imagealphablending($dst, false); imagesavealpha($dst, true);
    imagecopyresampled($dst, $img, 0, 0, 0, 0, $nw, $nh, $w, $h);
    imagedestroy($img);
    if ($turn) { $r = imagerotate($dst, $turn, 0); imagedestroy($dst); $dst = $r; imagesavealpha($dst, true); }

    $tmp = $out . '.' . bin2hex(random_bytes(4)) . '.tmp';
    $ok = @imagewebp($dst, $tmp, 80);
    imagedestroy($dst);
    if ($ok && @rename($tmp, $out)) return $outRel;
    @unlink($tmp);
    return is_file($out) ? $outRel : $rel;
}

function ja_thumb_purge($rel) {
    $name = basename((string)$rel);
    if ($name === '') return;
    foreach (JA_THUMB_WIDTHS as $w) @unlink(__DIR__ . '/uploads/thumbs/' . $w . '-' . $name . '.webp');
}
