//! Run with cargo run --no-default-features --example hello.
use agentbox::{Client, Group, Profile, Result, request_id};

async fn use_guest(group: &Group, profile: Profile) -> Result<()> {
    let agent = group.spawn("echo", profile, 60, &request_id()).await?;
    let command = agent.exec(&["cat"], 15, &request_id()).await?;
    let (mut stdin, output) = command.split();
    let payload = b"hello from the Rust SDK\n";
    let (_, answer) = tokio::try_join!(
        async {
            stdin.write(payload).await?;
            stdin.close_stdin().await
        },
        output.collect()
    )?;
    assert_eq!(answer.code, 0);
    assert_eq!(answer.stdout, payload);
    group.put("output", &answer.stdout, &request_id()).await?;
    agent.stop(&request_id()).await?;
    let report = group.wait_reclaimed(&agent.batch_id, 30).await?;
    assert_eq!(report["destroyed"], 1);
    let objects = group.artifacts().await?;
    assert_eq!(objects.len(), 1);
    assert_eq!(objects[0].key, "output");
    assert_eq!(objects[0].bytes, payload.len() as u64);
    println!("{}", String::from_utf8_lossy(&group.get("output").await?));
    assert!(group.remove("output", &request_id()).await?);
    Ok(())
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    let client = Client::from_env()?;
    let info = client.info().await?;
    let profile = Profile::microvm(info["image"].as_str().unwrap());
    let group = client
        .create(
            "rust-sdk",
            1,
            info["slot_memory_mib"].as_u64().unwrap(),
            &request_id(),
        )
        .await?;
    let result = use_guest(&group, profile).await;
    group.delete(true, &request_id()).await?;
    result
}
