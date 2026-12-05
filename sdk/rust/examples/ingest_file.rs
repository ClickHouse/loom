use clickhouse_loom::{Client, FileIngestOptions, IngestWaitOptions};
use std::{
    env,
    error::Error,
    fs::OpenOptions,
    io::{self, Write},
    path::Path,
    time::Duration,
};

fn save_id(path: &Path, id: &str) -> io::Result<()> {
    let mut saved = OpenOptions::new().write(true).create_new(true).open(path)?;
    writeln!(saved, "{id}")
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn Error>> {
    let path = env::args().nth(1).ok_or("usage: ingest_file <path>")?;
    let client = Client::builder(
        env::var("LOOM_ORG")?,
        env::var("LOOM_NAMESPACE")?,
        "file-example",
    )
    .base_url(env::var("LOOM_BASE_URL").unwrap_or_else(|_| "http://localhost:7777".into()))
    .api_key(env::var("LOOM_TOKEN").unwrap_or_default())
    .build()?;
    let job = client
        .knowledge_start_file_ingest_with_options(
            &path,
            FileIngestOptions::default().tags(["example"]),
        )
        .await?
        .data;
    save_id(Path::new("ingestion-id.txt"), &job.ingestion_id).map_err(|error| {
        format!(
            "job {} started; cannot save its ID: {error}",
            job.ingestion_id
        )
    })?;
    let status = client
        .knowledge_wait_for_ingest_with_options(
            &job.ingestion_id,
            IngestWaitOptions::default().timeout(Duration::from_secs(120)),
        )
        .await?
        .data;
    if !status.found
        || !matches!(status.state.as_str(), "ready" | "partial")
        || status.retrieval != "ready"
    {
        return Err(format!(
            "ingestion {}: {} ({})",
            job.ingestion_id, status.state, status.error_message
        )
        .into());
    }
    let bytes = client.knowledge_download(&job.source_uri).await?;
    println!(
        "{}: {} bytes, revision {:?}",
        job.source_uri,
        bytes.len(),
        status.revision
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn saving_a_job_id_never_overwrites_the_input_or_an_earlier_id() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("ingestion-id.txt");
        std::fs::write(&path, b"original file").unwrap();
        assert_eq!(
            save_id(&path, "job").unwrap_err().kind(),
            io::ErrorKind::AlreadyExists
        );
        assert_eq!(std::fs::read(&path).unwrap(), b"original file");
        let new_path = dir.path().join("new-id.txt");
        save_id(&new_path, "job").unwrap();
        assert_eq!(std::fs::read(new_path).unwrap(), b"job\n");
    }
}
