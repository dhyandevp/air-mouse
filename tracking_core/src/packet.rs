#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
pub struct ParsedPacket {
    /// Gyro rates in deg/s (for V2 AM2 packets) or raw integer units (for legacy packets).
    pub gyro: [f64; 3],
    pub left: i32,
    pub right: i32,
    pub dt_us: u32,
    /// 1 for AM2 high-precision 3-axis deg/s packet, 0 for legacy 4-int dx,dy,left,right packet.
    pub is_v2: i32,
    /// 1 when firmware anti-slip click freeze is active (cursor must stay frozen at 0,0).
    pub frozen: i32,
}

/// Parses either:
/// - V2: `AM2,<gx_cdps>,<gy_cdps>,<gz_cdps>,<left>,<right>,<dt_us>[,<frozen>]`
/// - Legacy: `<dx>,<dy>,<left>,<right>`
pub fn parse_packet_line(line: &str) -> Option<ParsedPacket> {
    let trimmed = line.trim();
    if trimmed.is_empty() {
        return None;
    }

    if let Some(rest) = trimmed.strip_prefix("AM2,") {
        let mut parts = rest.split(',');
        let gx: i64 = parts.next()?.trim().parse().ok()?;
        let gy: i64 = parts.next()?.trim().parse().ok()?;
        let gz: i64 = parts.next()?.trim().parse().ok()?;
        let left: i32 = parts.next()?.trim().parse().ok()?;
        let right: i32 = parts.next()?.trim().parse().ok()?;
        let dt_us: u32 = parts.next()?.trim().parse().ok()?;
        let frozen = match parts.next() {
            Some(tok) => {
                if parts.next().is_some() {
                    return None;
                }
                let f: i32 = tok.trim().parse().ok()?;
                if f != 0 { 1 } else { 0 }
            }
            None => 0,
        };
        return Some(ParsedPacket {
            gyro: [gx as f64 / 100.0, gy as f64 / 100.0, gz as f64 / 100.0],
            left: if left != 0 { 1 } else { 0 },
            right: if right != 0 { 1 } else { 0 },
            dt_us,
            is_v2: 1,
            frozen,
        });
    }

    let mut parts = trimmed.split(',');
    let dx: i64 = parts.next()?.trim().parse().ok()?;
    let dy: i64 = parts.next()?.trim().parse().ok()?;
    let left: i32 = parts.next()?.trim().parse().ok()?;
    let right: i32 = parts.next()?.trim().parse().ok()?;
    if parts.next().is_some() {
        return None;
    }

    Some(ParsedPacket {
        gyro: [dx as f64, dy as f64, 0.0],
        left: if left != 0 { 1 } else { 0 },
        right: if right != 0 { 1 } else { 0 },
        dt_us: 10_000,
        is_v2: 0,
        frozen: 0,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_v2_packet_with_and_without_frozen() {
        let pkt = parse_packet_line("AM2,-1250,45,380,1,0,8012\n").unwrap();
        assert_eq!(pkt.is_v2, 1);
        assert_eq!(pkt.frozen, 0);
        assert!((pkt.gyro[0] - (-12.5)).abs() < 1e-9);

        let pkt_f = parse_packet_line("AM2,0,0,0,1,0,8000,1").unwrap();
        assert_eq!(pkt_f.is_v2, 1);
        assert_eq!(pkt_f.frozen, 1);
        assert_eq!(pkt_f.left, 1);
    }

    #[test]
    fn parses_legacy_packet() {
        let pkt = parse_packet_line("3,-2,0,1").unwrap();
        assert_eq!(pkt.is_v2, 0);
        assert_eq!(pkt.frozen, 0);
        assert!((pkt.gyro[0] - 3.0).abs() < 1e-9);
        assert!((pkt.gyro[1] - (-2.0)).abs() < 1e-9);
        assert_eq!(pkt.right, 1);
    }

    #[test]
    fn rejects_telemetry_and_malformed_lines() {
        assert!(parse_packet_line("WIFI_CONNECTED_IP:192.168.1.50").is_none());
        assert!(parse_packet_line("1,2,3").is_none());
        assert!(parse_packet_line("AM2,1,2,3").is_none());
        assert!(parse_packet_line("AM2,1,2,3,0,0,8000,1,99").is_none());
    }
}
