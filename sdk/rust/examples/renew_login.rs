use clickhouse_loom::{Client, StoredLogin};

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let profile = std::env::args().nth(1).unwrap_or_else(|| "default".into());
    let client = Client::builder("", "", "profile-example")
        .credential_provider(StoredLogin::profile(profile)?)
        .build()?;
    let memory = client.get("preference").await?;
    println!("found: {}", memory.found);
    Ok(())
}
