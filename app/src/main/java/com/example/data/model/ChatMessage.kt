package com.example.data.model

import androidx.room.Entity
import androidx.room.PrimaryKey

@Entity(tableName = "chat_messages")
data class ChatMessage(
    @PrimaryKey(autoGenerate = true) val id: Long = 0,
    val sessionId: String = "default_session",
    val sender: String, // "user", "assistant", or "system"
    val text: String,
    val timestamp: Long = System.currentTimeMillis(),
    val personaName: String = "AI Assistant"
)
